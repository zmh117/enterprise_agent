"""Safe bounded reads beneath an authorized directory; no collection or snapshots."""

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path, PurePosixPath
import stat
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError


def relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or "\\" in value
        or "\0" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise CodeKnowledgeError("code_source_path_invalid")
    return path.as_posix()


FileStamp = tuple[int, int, int, int, int, int]


def file_stamp(info: os.stat_result) -> FileStamp:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@contextmanager
def _open_beneath(root: Path, relative: str) -> Iterator[int]:
    """Open every component relative to a held directory FD, disallowing symlink races."""
    parts = relative_path(relative).split("/")
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        try:
            yield file_fd
        finally:
            os.close(file_fd)
    except OSError:
        raise CodeKnowledgeError("code_source_unreadable_or_link") from None
    finally:
        os.close(descriptor)


def stamp_beneath(root: Path, relative: str) -> FileStamp:
    with _open_beneath(root, relative) as fd:
        return file_stamp(os.fstat(fd))


def read_stamped(root: Path, relative: str, limit: int) -> tuple[bytes, FileStamp]:
    with _open_beneath(root, relative) as fd:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise CodeKnowledgeError("code_source_file_size_or_type")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
        stamp = file_stamp(before)
        if stamp != file_stamp(os.fstat(fd)) or len(data) != before.st_size:
            raise CodeKnowledgeError("code_source_changed")
        return data, stamp


def _read_beneath(root: Path, relative: str, limit: int) -> bytes:
    return read_stamped(root, relative, limit)[0]
