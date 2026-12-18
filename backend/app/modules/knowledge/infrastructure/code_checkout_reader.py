"""Bounded host-only SVN working-copy metadata and pristine reads, without SVN CLI.

Runtime supports the installed SVN working-copy format 31. Unknown formats fail
closed. Only bounded candidates and validated text reach invocation-local search.
"""

from copy import deepcopy
from dataclasses import dataclass
import zlib
from contextlib import contextmanager, nullcontext
from collections.abc import Callable, Iterator
from hashlib import sha1, sha256
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from typing import Any
from urllib.parse import quote

from app.modules.knowledge.domain.code_text import decode_source
from app.modules.knowledge.domain.code_answers import code_path, path_in_scope
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_identity import CheckoutIdentity
from app.modules.knowledge.infrastructure.code_source import (
    FileStamp,
    file_stamp,
    stamp_beneath,
    read_stamped,
)

MAX_FILE = 15 * 1024 * 1024
SEARCH_CACHE_BYTES = 96 * 1024 * 1024
SEARCH_CACHE_ENTRIES = 16384


def svn_properties(raw: bytes | None) -> dict[str, str]:  # noqa: C901
    """Parse the bounded property skel emitted by format-31 SVN, no expressions."""
    if raw is None:
        return {}
    if not isinstance(raw, bytes) or len(raw) > 65536:
        raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID")
    position = 0

    def item(depth: int) -> Any:
        nonlocal position
        if depth > 1:
            raise ValueError
        while position < len(raw) and raw[position : position + 1].isspace():
            position += 1
        if position >= len(raw):
            raise ValueError
        if raw[position] == 40:
            position += 1
            result: list[Any] = []
            while position < len(raw):
                while position < len(raw) and raw[position : position + 1].isspace():
                    position += 1
                if position < len(raw) and raw[position] == 41:
                    position += 1
                    return result
                result.append(item(depth + 1))
                if len(result) > 256:
                    raise ValueError
            raise ValueError
        start = position
        while (
            position < len(raw)
            and not raw[position : position + 1].isspace()
            and raw[position] not in (40, 41)
        ):
            position += 1
        token = raw[start:position]
        if not token:
            raise ValueError
        if token.isdigit():
            length = int(token)
            if position >= len(raw) or raw[position] != 32 or position + 1 + length > len(raw):
                raise ValueError
            position += 1
            value = raw[position : position + length]
            position += length
            return value
        return token

    try:
        values = item(0)
        if not isinstance(values, list) or len(values) % 2 or raw[position:].strip():
            raise ValueError
        result = {
            values[i].decode("utf-8"): values[i + 1].decode("utf-8")
            for i in range(0, len(values), 2)
        }
        if len(result) * 2 != len(values):
            raise ValueError
        return result
    except (ValueError, UnicodeError, AttributeError, IndexError):
        raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID") from None


@dataclass(frozen=True, slots=True)
class _IndexedFile:
    pristine_path: str
    pristine: FileStamp
    working: FileStamp
    content: bytes
    compressed: bool

    def unchanged(self, root: Path, path: str) -> bool:
        return (
            stamp_beneath(root, path) == self.working
            and stamp_beneath(root, self.pristine_path) == self.pristine
        )


class CodeCheckoutReader:
    def __init__(self, root: Path, grant: dict[str, Any]) -> None:
        self.grant = grant
        # Only the mount's serialized Grep path uses this cache. Read evidence never does.
        self._index: dict[str, _IndexedFile] = {}
        self._scope: tuple[FileStamp, dict[str, Any]] | None = None
        self.index_hits = 0
        self.index_proof: dict[str, Any] = {}
        self._cache_size = 0
        self.root = root / code_path(grant["directory"])
        self.identity = CheckoutIdentity(self.root, grant["physical_key"])
        self._identity()
        # 缺项只有在获权时的工作副本元数据仍然有效时才可能是输入错误。
        self._admission_stamp = stamp_beneath(self.root, ".svn/wc.db")

    def _identity(self) -> None:
        self.identity.check()

    def check_target(self, path: str) -> None:
        """只检查显式工具目标。内部枚举、索引候选和证据复验始终严格检查。"""
        if not path or not path_in_scope(path, self.grant["allowed_paths"]):
            return  # 搜索父目录和未授权路径仍由 tracked 的原有范围规则处理。
        parts = code_path(path).split("/")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            parent = os.open(self.root, flags)
            try:
                for index, part in enumerate(parts):
                    try:
                        entry = os.stat(part, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        self._confirm_absence(parts[: index + 1], parent)
                        raise CodeKnowledgeError("CODE_SOURCE_TARGET_NOT_FOUND") from None
                    if stat.S_ISLNK(entry.st_mode):
                        raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
                    if index < len(parts) - 1:
                        child = os.open(part, flags, dir_fd=parent)
                        os.close(parent)
                        parent = child
            finally:
                os.close(parent)
        except OSError:
            raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED") from None

    def _confirm_absence(self, parts: list[str], parent: int) -> None:
        prefix = "/".join(parts)
        roots = (*self.grant["allowed_paths"], *self.grant.get("selected_paths", []))
        if any(p == prefix or p.startswith(prefix + "/") for p in roots):
            raise CodeKnowledgeError("CODE_CHECKOUT_DIRTY")
        if stamp_beneath(self.root, ".svn/wc.db") != self._admission_stamp:
            raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
        before = file_stamp(os.fstat(parent))
        with self._metadata() as db:
            for end in range(len(parts)):
                self.tracked("/".join(parts[:end]), directory=True, search_parent=True, metadata=db)
            for table in ("NODES", "ACTUAL_NODE"):
                found = db.execute(
                    f"SELECT 1 FROM {table} WHERE local_relpath=? OR "
                    "(local_relpath>=? AND local_relpath<?) LIMIT 1",
                    (prefix, prefix + "/", prefix + "0"),
                ).fetchone()
                if found:
                    raise CodeKnowledgeError("CODE_CHECKOUT_DIRTY")
        # 退出只读事务并完成身份复核后再报告可纠正的错误。
        if (
            stamp_beneath(self.root, ".svn/wc.db") != self._admission_stamp
            or before != file_stamp(os.fstat(parent))
            or before != file_stamp(self.root.joinpath(*parts[:-1]).lstat())
        ):
            raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
        try:
            os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")

    @contextmanager
    def _metadata(self, *, search: bool = False) -> Iterator[sqlite3.Connection]:
        self._identity()
        directory = None
        metadata = None
        descriptor = None
        connection = None
        try:
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            metadata = os.open(
                ".svn", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            descriptor = os.open(
                "wc.db", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=metadata
            )
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_size > 128 * 1024**2:
                raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID")
            # The production Runtime is Linux on each supported Docker host. A held
            # FD prevents a pathname swap from replacing the checked SQLite file.
            fd_path = Path(f"/proc/self/fd/{descriptor}")
            target = str(fd_path) if fd_path.exists() else str(self.root / ".svn/wc.db")
            connection = sqlite3.connect(
                "file:" + quote(target, safe="/") + "?mode=ro&immutable=1", uri=True, timeout=1
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            if connection.execute("PRAGMA user_version").fetchone()[0] != 31:
                raise CodeKnowledgeError("CODE_CHECKOUT_FORMAT_UNSUPPORTED")
            if search:
                scope = (file_stamp(before), deepcopy(self.grant))
                if scope != self._scope:
                    self._index.clear()
                    self._cache_size = 0
                    self._scope = scope
            yield connection
            after = os.fstat(descriptor)
            live = os.stat(self.root / ".svn/wc.db", follow_symlinks=False)
            self._identity()
            if not os.path.samestat(live, after):
                raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
            if file_stamp(before) != file_stamp(after):
                raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
        except PermissionError:
            raise CodeKnowledgeError("CODE_CHECKOUT_PERMISSION_DENIED") from None
        except (OSError, sqlite3.Error):
            raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID") from None
        finally:
            if connection is not None:
                connection.close()
            if descriptor is not None:
                os.close(descriptor)
            if metadata is not None:
                os.close(metadata)
            if directory is not None:
                os.close(directory)

    def tracked(
        self,
        path: str,
        *,
        directory: bool = False,
        search_parent: bool = False,
        metadata: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        path = code_path(path, root=directory)
        in_scope = path_in_scope(path, self.grant["allowed_paths"])
        parent = (
            directory
            and search_parent
            and any(
                not path or allowed.startswith(path + "/")
                for allowed in self.grant["allowed_paths"]
            )
        )
        if not in_scope and not parent:
            raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
        with self._metadata() if metadata is None else nullcontext(metadata) as conn:
            rows = conn.execute(
                "SELECT n.*,r.uuid FROM NODES n JOIN REPOSITORY r ON r.id=n.repos_id WHERE local_relpath=?",
                (path,),
            ).fetchall()
            actual = conn.execute(
                "SELECT 1 FROM ACTUAL_NODE WHERE local_relpath=?", (path,)
            ).fetchone()
            if len(rows) != 1 or actual:
                raise CodeKnowledgeError("CODE_CHECKOUT_DIRTY")
            row = dict(rows[0])
        expected = "/".join(p for p in (self.grant["branch_path"].strip("/"), path) if p)
        if (
            row["op_depth"] != 0
            or row["presence"] != "normal"
            or row["file_external"]
            or row["moved_here"]
            or row["moved_to"]
            or row["symlink_target"]
            or row["revision"] != self.grant["revision"]
            or row["uuid"] != self.grant["repository_uuid"]
            or row["repos_path"] != expected
            or row["kind"] != ("dir" if directory else "file")
        ):
            raise CodeKnowledgeError("CODE_CHECKOUT_SOURCE_MISMATCH")
        target = self.root / path
        if target.resolve(strict=True) != target or target.is_symlink():
            raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
        return row

    def read(self, path: str, start: int, limit: int) -> dict[str, Any]:
        if type(start) is not int or type(limit) is not int or start < 1 or not 1 <= limit <= 400:
            raise CodeKnowledgeError("CODE_SOURCE_READ_LIMIT")
        data = self.verified_text(path)
        lines = data.pop("text").splitlines(keepends=True)
        selected = lines[start - 1 : start - 1 + limit]
        excerpt = "".join(selected)
        if not selected or len(excerpt.encode()) > 64 * 1024:
            raise CodeKnowledgeError("CODE_SOURCE_READ_LIMIT")
        return dict(
            **data,
            text=excerpt,
            line_start=start,
            line_end=start + len(selected) - 1,
            read_content_hash=sha256(excerpt.encode()).hexdigest(),
        )

    def search_candidates(
        self, path: str, patterns: str | tuple[str, ...], *, type_patterns: tuple[str, ...] = ("*",)
    ) -> Iterator[str | None]:
        """Page scoped SVN metadata. None means a scoped filename did not match.

        Filtering before the caller's scan budget avoids the former 10001-row
        failure, while yielding nonmatches lets the caller bound enumeration time.
        No filesystem walk, untracked item, or unauthorized sibling is returned.
        """
        path = code_path(path, root=True)
        self.tracked(path, directory=(self.root / path).is_dir(), search_parent=True)
        patterns = (patterns,) if isinstance(patterns, str) else patterns
        prefix = path + "/" if path else ""
        scopes: list[str] = []
        scope_args: list[str] = []
        for allowed in self.grant["allowed_paths"]:
            subtree = allowed + "/" if allowed else ""
            scopes.append("(local_relpath=? OR (local_relpath>=? AND local_relpath<?))")
            scope_args.extend((allowed, subtree, subtree + chr(0x10FFFF)))
        cursor = ""
        while True:
            with self._metadata() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT local_relpath FROM NODES WHERE kind='file' "
                    "AND local_relpath>? AND (local_relpath=? OR "
                    "(local_relpath>=? AND local_relpath<?)) AND (" + " OR ".join(scopes) + ") "
                    "ORDER BY local_relpath LIMIT 512",
                    (cursor, path, prefix, prefix + chr(0x10FFFF), *scope_args),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                candidate = row[0]
                relative = (
                    candidate[len(prefix) :]
                    if candidate.startswith(prefix)
                    else Path(candidate).name
                )
                matches = any(
                    PurePosixPath(relative).match(pattern)
                    or (pattern.startswith("**/") and PurePosixPath(relative).match(pattern[3:]))
                    for pattern in patterns
                )
                yield (
                    candidate
                    if matches and any(PurePosixPath(relative).match(p) for p in type_patterns)
                    else None
                )
            cursor = rows[-1][0]

    @contextmanager
    def search_session(self) -> Iterator[Callable[[str], bytes]]:
        """One pinned, checked SVN metadata handle for a bounded scan."""
        with self._metadata(search=True) as conn:

            def load(path: str) -> bytes:
                entry = self._index.get(path)
                if entry is not None and entry.unchanged(self.root, path):
                    self.index_hits += 1
                    return zlib.decompress(entry.content) if entry.compressed else entry.content
                if entry is not None:
                    self._cache_size -= len(self._index.pop(path).content)
                row = self.tracked(path, metadata=conn)
                pristine, working, base, base_stamp, live_stamp = self._verified_pair(path, row)
                text, _ = self._normalize(pristine, working, row["properties"])
                raw = text.encode("utf-8")
                # Keep a stable working set on oversized trees. Sequential scans
                # must not evict all the entries the next pass will need.
                if (
                    len(self._index) < SEARCH_CACHE_ENTRIES
                    and self._cache_size < SEARCH_CACHE_BYTES
                ):
                    packed = zlib.compress(raw, 1) if len(raw) >= 1024 else raw
                    compressed = len(packed) < len(raw)
                    content = packed if compressed else raw
                    if self._cache_size + len(content) <= SEARCH_CACHE_BYTES:
                        self._index[path] = _IndexedFile(
                            base, base_stamp, live_stamp, content, compressed
                        )
                        self._cache_size += len(content)
                return raw

            yield load

    def _verified_pair(
        self, path: str, row: dict[str, Any]
    ) -> tuple[bytes, bytes, str, FileStamp, FileStamp]:
        checksum = row["checksum"]
        if not isinstance(checksum, str) or not re.fullmatch(r"\$sha1\$[0-9a-f]{40}", checksum):
            raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID")
        checksum = checksum.removeprefix("$sha1$")
        base = f".svn/pristine/{checksum[:2]}/{checksum}.svn-base"
        pristine, base_stamp = read_stamped(self.root, base, MAX_FILE)
        if sha1(pristine).hexdigest() != checksum:
            raise CodeKnowledgeError("CODE_CHECKOUT_PRISTINE_CHANGED")
        working, live_stamp = read_stamped(self.root, path, MAX_FILE)
        return pristine, working, base, base_stamp, live_stamp

    @staticmethod
    def _normalize(pristine: bytes, working: bytes, props: bytes | None) -> tuple[str, str]:
        text, encoding = decode_source(pristine)
        actual = text if pristine == working else decode_source(working)[0]
        properties = svn_properties(props)
        if "svn:special" in properties:
            raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
        equivalent, expected = actual, text
        if "svn:eol-style" in properties:
            if properties["svn:eol-style"] not in {"native", "LF", "CRLF", "CR"}:
                raise CodeKnowledgeError("CODE_CHECKOUT_METADATA_INVALID")
            equivalent, expected = (
                v.replace("\r\n", "\n").replace("\r", "\n") for v in (equivalent, expected)
            )
        keywords = properties.get("svn:keywords", "").split()
        aliases = [
            {"Date", "LastChangedDate"},
            {"Revision", "Rev", "LastChangedRevision"},
            {"Author", "LastChangedBy"},
            {"HeadURL", "URL"},
            {"Id"},
            {"Header"},
        ]
        names = set()
        for keyword in keywords:
            name = keyword.split("=", 1)[0]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,80}", name):
                raise CodeKnowledgeError("CODE_SOURCE_KEYWORDS_UNSUPPORTED")
            names.update(next((group for group in aliases if name in group), {name}))
        for name in sorted(names):
            expression = re.compile(r"\$" + re.escape(name) + r"(?::[^\r\n$]*)?\$")
            equivalent, expected = (
                expression.sub("$" + name + "$", v) for v in (equivalent, expected)
            )
        if equivalent != expected:
            raise CodeKnowledgeError("CODE_CHECKOUT_DIRTY")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text, encoding

    def verified_text(self, path: str) -> dict[str, Any]:
        row = self.tracked(path)
        pristine, working, _, _, _ = self._verified_pair(path, row)
        text, encoding = self._normalize(pristine, working, row["properties"])
        return dict(
            text=text,
            repository_content_hash=sha256(pristine).hexdigest(),
            representation=dict(
                source_encoding=encoding,
                newline="LF",
                keyword_policy="repository_unexpanded",
                working_content_hash=sha256(working).hexdigest(),
                line_mapping="identity",
            ),
        )
