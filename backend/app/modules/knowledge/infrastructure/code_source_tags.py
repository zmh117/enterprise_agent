"""Bounded Universal Ctags adapter for already verified, synthetic file names only."""

from collections.abc import Callable
import json
import os
from pathlib import Path
import selectors
import sqlite3
import subprocess
import tempfile
import time
from typing import Any

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_operation_heartbeat import watch_svn_process

CTAGS = "/usr/bin/ctags-universal"
SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".js", ".mjs", ".jsx"}
MAX_OUTPUT = 4 * 1024**2


def _run(root: Path, names: list[str], check: Callable[[], object]) -> bytes:
    # prlimit execs the target in place. No shell, project paths, options, or ambient env.
    args = [
        "/usr/bin/prlimit",
        "--as=268435456",
        "--cpu=4",
        "--fsize=4194304",
        "--",
        CTAGS,
        "--options=NONE",
        "--output-format=json",
        "--fields=+neK",
        "--kinds-C++=+p",
        "--kinds-C=+p",
        "--sort=no",
        "-f",
        "-",
        *names,
    ]
    deadline = time.monotonic() + 5
    data = bytearray()
    with subprocess.Popen(
        args,
        cwd=root,
        env={"LC_ALL": "C.UTF-8", "HOME": str(root), "TMPDIR": str(root)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            assert proc.stdout
            with watch_svn_process(proc), selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    check()
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    if not poll.select(0.1):
                        continue
                    block = os.read(proc.stdout.fileno(), 65536)
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > MAX_OUTPUT:
                        raise ValueError("tag limit")
                if proc.wait(timeout=0.5):
                    raise ValueError("parser failed")
            return bytes(data)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def _field(tag: dict[str, Any], key: str, size: int, default: str | None = None) -> str:
    value = tag.get(key, default)
    if (
        not isinstance(value, str)
        or len(value) > size
        or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    ):
        raise ValueError("invalid tag")
    return value


Tag = tuple[int, str, str, str, str, int, int | None]


def parse(raw: bytes, files: dict[str, tuple[int, int]]) -> list[Tag]:
    result: list[Tag] = []
    for line in raw.splitlines():
        if len(line) > 65536 or len(result) >= 30000:
            raise ValueError("tag limit")
        item = json.loads(line)
        if not isinstance(item, dict) or item.get("_type") != "tag":
            raise ValueError("invalid tag")
        file_id, last = files[_field(item, "path", 64)]
        start, end = item.get("line"), item.get("end")
        if (
            type(start) is not int
            or not 1 <= start <= last
            or (end is not None and (type(end) is not int or not start <= end <= last))
        ):
            raise ValueError("invalid location")
        kind = _field(item, "kind", 48)
        name = _field(item, "name", 128)
        if not name or not kind:
            raise ValueError("invalid name")
        role = {
            "prototype": "declaration",
            "externvar": "declaration",
            "function": "definition",
            "method": "definition",
            "class": "definition",
            "enum": "definition",
        }.get(kind, "unknown")
        result.append((file_id, name, kind, _field(item, "scope", 256, ""), role, start, end))
    return result


def extract(
    db: sqlite3.Connection, batch: list[tuple[int, str, bytes]], check: Callable[[], object]
) -> None:
    if not batch:
        return
    files = {}
    try:
        with tempfile.TemporaryDirectory(prefix="source-tags-") as tmp:
            for file_id, suffix, raw in batch:
                if suffix not in SUFFIXES or type(file_id) is not int or file_id < 1:
                    raise ValueError("invalid synthetic file")
                name = f"{file_id}{suffix}"
                files[name] = (file_id, raw.count(b"\n") + 1)
                (Path(tmp) / name).write_bytes(raw)
            tags = parse(_run(Path(tmp), list(files), check), files)
    except CodeKnowledgeError:
        raise
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, RecursionError):
        check()
        return  # pending files stay explicitly uncovered
    db.executemany("INSERT INTO source_symbols VALUES (?,?,?,?,?,?,?)", tags)
    db.executemany(
        "UPDATE source_files SET symbols=1 WHERE id=?", [(i,) for i, _ in files.values()]
    )
