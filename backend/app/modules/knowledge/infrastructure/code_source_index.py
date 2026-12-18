"""只读派生索引的身份和存储边界。路径永远来自服务端。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import zlib
from typing import Any
from urllib.parse import quote

from app.modules.knowledge.infrastructure.code_source import file_stamp, stamp_beneath

_PAIR = re.compile("(?=([一-鿿]{2}))")


def pair_bit(pair: str) -> tuple[int, int]:
    return divmod(zlib.crc32(pair.encode()) & 2047, 8)


def han_bitmap(text: str) -> bytes:
    bits = bytearray(256)
    for match in _PAIR.finditer(text):
        pos, bit = pair_bit(match[1])
        bits[pos] |= 1 << bit
    return bytes(bits)


def han_pair(text: str) -> bool:
    return len(text) == 2 and _PAIR.match(text) is not None


FORMAT = (2, "svn-text-v1", "universal-ctags-5.9.20210829.0-v1")
MAX_INDEX = 1024**3
IDENTITY = (
    "checkout_id",
    "physical_key",
    "source_id",
    "repository_uuid",
    "branch_path",
    "selected_paths",
)
MARKER = ".managed-v1"


def enabled() -> bool:
    return os.getenv("CODE_SOURCE_INDEX_ENABLED", "false").lower() in {"true", "1"}


def identity(grant: dict[str, Any]) -> str:
    return json.dumps([FORMAT, *(grant[k] for k in IDENTITY)], separators=(",", ":"))


def directory(root: Path, checkout_id: str, *, create: bool = False) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", checkout_id):
        raise ValueError("invalid checkout")
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("invalid volume root")
    parent = root.stat()
    folder = root
    for part in (".source-index", checkout_id):
        folder = folder / part
        if create:
            try:
                folder.mkdir(mode=0o750)
            except FileExistsError:
                pass
            else:
                os.chmod(folder, 0o750, follow_symlinks=False)
                (folder / MARKER).touch(mode=0o640, exist_ok=False)
        info = folder.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != parent.st_uid
            or info.st_gid != parent.st_gid
            or stat.S_IMODE(info.st_mode) != 0o750
            or folder.resolve(strict=True) != folder
        ):
            raise ValueError("unmanaged index directory")
        marker = (folder / MARKER).lstat()
        if (
            not stat.S_ISREG(marker.st_mode)
            or marker.st_nlink != 1
            or marker.st_size
            or marker.st_uid != parent.st_uid
            or marker.st_gid != parent.st_gid
            or marker.st_mode & 0o027
        ):
            raise ValueError("invalid index marker")
    return folder


def unchanged(root: Path, path: str, checksum: str, stamps: str) -> bool:
    ident = checksum.removeprefix("$sha1$")
    base = f".svn/pristine/{ident[:2]}/{ident}.svn-base"
    original, working = json.loads(stamps)
    # Mismatches go through the original pristine + working content checks.
    return tuple(working) == stamp_beneath(root, path) and tuple(original) == stamp_beneath(
        root, base
    )


def file_digest(fd: int, check: Callable[[], object]) -> str:
    total = 0
    sha = hashlib.sha256()
    while True:
        check()
        block = os.read(fd, 1024 * 1024)
        if not block:
            return sha.hexdigest()
        total += len(block)
        if total > MAX_INDEX:
            raise ValueError("oversized index")
        sha.update(block)


@contextmanager
def open_snapshot(
    root: Path,
    grant: dict[str, Any],
    check: Callable[[], object],
    *,
    previous: bool = False,
    verified: dict[str, Any] | None = None,
) -> Iterator[sqlite3.Connection]:
    sha = grant["source_index_sha256"]
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("invalid index digest")
    path = directory(root, grant["checkout_id"]) / (sha + ".db")
    owner = root.stat()
    folder_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder_fd)
    finally:
        os.close(folder_fd)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > MAX_INDEX
            or info.st_uid != owner.st_uid
            or info.st_gid != owner.st_gid
            or stat.S_IMODE(info.st_mode) != 0o440
        ):
            raise ValueError("invalid index file")
        key = (sha, file_stamp(info))
        if verified is None or verified.get("key") != key:
            if file_digest(fd, check) != sha:
                raise ValueError("damaged index")
            if verified is not None:
                verified["key"] = key
        target = Path(f"/proc/self/fd/{fd}")
        url = "file:" + quote(str(target if target.exists() else path)) + "?mode=ro&immutable=1"
        db = sqlite3.connect(url, uri=True, timeout=0)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            row = db.execute("SELECT identity,revision,generation FROM index_metadata").fetchone()
            if (
                not row
                or row[0] != identity(grant)
                or (not previous and row[1:] != (grant["revision"], grant["generation"]))
            ):
                raise ValueError("index mismatch")
            yield db
            check()
            if file_stamp(path.lstat()) != key[1] or file_stamp(os.fstat(fd)) != key[1]:
                raise ValueError("index replaced")
        finally:
            db.close()
    finally:
        os.close(fd)
