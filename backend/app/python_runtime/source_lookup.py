"""Optional source navigation. Only Read can create evidence."""

from collections.abc import Callable
from hashlib import sha256
import json
import re
import sqlite3
import time
from typing import Any

from app.modules.knowledge.domain.code_answers import code_path, path_in_scope
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure import code_source_index as index
from app.modules.knowledge.infrastructure.code_checkout_reader import CodeCheckoutReader
from app.modules.knowledge.infrastructure.code_source import file_stamp
from app.python_runtime.branch_contract import DEPENDENCIES

NAME = "lookup_source_symbol"
SDK_NAME = f"mcp__knowledge_mcp__{NAME}"
DESCRIPTION = (
    "已知精确名称、仍需定位定义时优先使用。已知行段直接 Read，查调用方仍用 Grep。只读查 name，scope 可限定类或命名空间，path 可限定授权相对路径。"
    "返回声明或定义候选和覆盖提示。重名、宏和虚调用须 Grep 查引用再 Read 原文，"
    "空结果不能证明不存在，定位不能当证据。"
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name"],
    "properties": {
        key: {"type": "string", "minLength": 1, "maxLength": limit}
        for key, limit in (("name", 128), ("scope", 256), ("path", 2048))
    },
}
FAILURES = (OSError, sqlite3.Error, KeyError, ValueError)
MAX_SCOPE = 100000


def eligible(source: Any, tools: set[str]) -> bool:
    return bool(
        index.enabled()
        and isinstance(source, dict)
        and source.get("contract") == "code-source-capability/v3"
        and DEPENDENCIES.issubset(tools)
    )


def _scope(reader: CodeCheckoutReader, path: str) -> tuple[str, list[str]]:
    allowed = reader.grant["allowed_paths"]
    if not path_in_scope(path, allowed):
        allowed = [p for p in allowed if not path or p.startswith(path + "/")]
    else:
        allowed = [path]
    if not allowed:
        raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
    params = []
    for item in allowed:
        prefix = item + "/" if item else ""
        params.extend([item, prefix, prefix + chr(0x10FFFF)])
    return "(" + " OR ".join(["(path=? OR (path>=? AND path<?))"] * len(allowed)) + ")", params


def _match(terms: tuple[bytes, ...]) -> str:
    groups = []
    for raw in terms:
        term = raw.decode()
        if len(term) < 3:
            return ""
        # A subset of necessary trigrams may add candidates, never remove a match.
        positions = range(0, len(term) - 2, max(1, (len(term) - 2 + 7) // 8))
        grams = dict.fromkeys(term[i : i + 3] for i in positions)
        groups.append("(" + " AND ".join('"' + g.replace('"', '""') + '"' for g in grams) + ")")
    return " OR ".join(groups)


def _check_stamp(reader: CodeCheckoutReader, db: sqlite3.Connection) -> None:
    stamp = db.execute("SELECT metadata_stamp FROM index_metadata").fetchone()[0]
    if tuple(json.loads(stamp)) != file_stamp((reader.root / ".svn/wc.db").lstat()):
        raise ValueError("stale metadata")


def _filters(
    terms: tuple[bytes, ...], metrics: dict[str, int], available: bool
) -> tuple[list[tuple[int, int]], str] | None:
    pairs = [index.pair_bit(t.decode()) for t in terms if index.han_pair(t.decode())]
    long_terms = tuple(t for t in terms if not index.han_pair(t.decode()))
    expr = _match(long_terms)
    valid = bool(terms) and (not long_terms or bool(expr))
    if pairs:
        metrics["pair_considered"] = 1
    if not valid or not available:
        metrics["index_fallback"] = 1 if not valid else 2
        return None
    return pairs, expr


def exclusions(
    reader: CodeCheckoutReader,
    path: str,
    terms: tuple[bytes, ...],
    check: Callable[[], object],
    deadline: float,
    metrics: dict[str, int],
) -> dict[str, tuple[str, str]]:
    if not index.enabled():
        return {}
    where, args = _scope(reader, path)
    if path and (reader.root / path).is_file():
        metrics["single_file"] = 1
        metrics["index_fallback"] = 3
        return {}
    filters = _filters(terms, metrics, bool(reader.grant.get("source_index_sha256")))
    if filters is None:
        return {}
    pairs, expr = filters
    start = time.monotonic()
    cutoff = min(deadline, start + 1.0)

    def active() -> None:
        check()
        if time.monotonic() >= cutoff:
            raise TimeoutError

    try:
        with index.open_snapshot(
            reader.root.parent, reader.grant, active, verified=reader.index_proof
        ) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= cutoff), 5000)
            _check_stamp(reader, db)
            total = db.execute(f"SELECT count(*) FROM source_files WHERE {where}", args).fetchone()[
                0
            ]
            if total < 8 or total > MAX_SCOPE:
                metrics["index_fallback"] = 3
                return {}
            cap = min(4097, (total + 1) // 2)
            hits = (
                {
                    r[0]
                    for r in db.execute(
                        f"SELECT path FROM source_files WHERE {where} AND id IN "
                        "(SELECT rowid FROM source_fts WHERE source_fts MATCH ?) LIMIT ?",
                        (*args, expr, cap),
                    )
                }
                if expr
                else set()
            )
            if len(hits) >= cap:
                metrics["index_fallback"] = 3
                return {}
            skip = {}
            column = "han_pairs" if pairs else "NULL"
            for i, (name, checksum, stamps, bitmap) in enumerate(
                db.execute(
                    f"SELECT path,checksum,stamps,{column} FROM source_files WHERE {where} AND skip=''",
                    args,
                )
            ):
                if i % 256 == 0:
                    active()
                if pairs and (
                    not isinstance(bitmap, bytes)
                    or len(bitmap) != 256
                    or any(bitmap[pos] & (1 << bit) for pos, bit in pairs)
                ):
                    hits.add(name)
                    if len(hits) >= cap:
                        metrics["index_fallback"] = 3
                        return {}
                if name not in hits:
                    skip[name] = (checksum, stamps)
            active()
            _check_stamp(reader, db)
        metrics.update(index_used=1, index_candidates=len(hits), pair_used=int(bool(pairs)))
        return skip
    except CodeKnowledgeError:
        raise
    except FAILURES:
        check()
        metrics["index_fallback"] = 4
        return {}
    finally:
        metrics["index_ms"] = round((time.monotonic() - start) * 1000)


def lookup(
    reader: CodeCheckoutReader, args: dict[str, Any], check: Callable[[], object]
) -> dict[str, Any]:
    if (
        not isinstance(args, dict)
        or "name" not in args
        or any(
            k not in SCHEMA["properties"]
            or not isinstance(v, str)
            or not 1 <= len(v) <= SCHEMA["properties"][k]["maxLength"]
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in v)
            for k, v in args.items()
        )
        or not re.fullmatch(r"(?:[~$\w]+|operator(?:[+*/%<>=&|^!~-]+|\[\]|\(\)))", args["name"])
        or ("scope" in args and not re.fullmatch(r"[\w$~.]+(?:::[\w$~.]+)*", args["scope"]))
    ):
        raise CodeKnowledgeError("CODE_SOURCE_SEARCH_INVALID")
    path = code_path(args.get("path", "").removeprefix("source/"), root=True)
    where, params = _scope(reader, path)
    reader.check_target(path)
    reader.tracked(path, directory=not path or (reader.root / path).is_dir(), search_parent=True)
    found: list[dict[str, Any]] = []
    seen = set()
    truncated = False
    limit = time.monotonic() + 3

    def active() -> None:
        check()
        if time.monotonic() >= limit:
            raise TimeoutError

    try:
        if not index.enabled():
            raise ValueError("disabled")
        with index.open_snapshot(
            reader.root.parent, reader.grant, active, verified=reader.index_proof
        ) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= limit), 5000)
            _check_stamp(reader, db)
            incomplete = bool(
                db.execute(
                    f"SELECT 1 FROM source_files WHERE {where} AND symbols=0 LIMIT 1", params
                ).fetchone()
            )
            rows = db.execute(
                "SELECT path,kind,scope,role,start,end,hash FROM source_symbols s "
                f"JOIN source_files f ON s.file_id=f.id WHERE {where} AND name=? AND (? IS NULL OR scope=?) "
                "ORDER BY path,start,kind,scope,role,end LIMIT 33",
                (*params, args["name"], args.get("scope"), args.get("scope")),
            )
            for filename, kind, scope, role, start, end, digest in rows:
                check()
                if len(found) >= 32 or time.monotonic() >= limit:
                    truncated = True
                    break
                if filename not in seen:
                    actual = reader.verified_text(filename)["text"]
                    if sha256(actual.encode()).hexdigest() != digest:
                        raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
                    seen.add(filename)
                hit = dict(
                    path="source/" + filename,
                    kind=kind,
                    scope=scope,
                    role=role,
                    line=start,
                    end=end,
                )
                if len(json.dumps(found + [hit], ensure_ascii=False).encode()) > 31000:
                    truncated = True
                    break
                found.append(hit)
            _check_stamp(reader, db)
        return dict(
            status="partial" if incomplete or truncated else "indexed",
            matches=found,
            truncated=truncated,
            hint="仅供定位。未命中、覆盖不全或截断不能排除其他实现。用 Grep 查实际引用，按需收窄 scope 或 path，Read 核验原文。",
        )
    except CodeKnowledgeError:
        raise
    except FAILURES:
        return dict(
            status="unavailable",
            matches=[],
            truncated=False,
            hint="符号索引不可用，改用 Grep 查引用或在已知授权子目录 Glob，再 Read 核验。不要原样重试。",
        )
