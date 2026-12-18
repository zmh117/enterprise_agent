"""Bounded, invocation-local UTF-8 inputs for native Grep. Never source evidence."""

from hashlib import sha256
from pathlib import PurePosixPath
import re
import uuid
import os
import shutil
import subprocess
import time
from collections.abc import Callable

from app.python_runtime.code_search_options import search_options  # noqa: F401
from typing import Any

from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_reader import CodeCheckoutReader
from app.python_runtime import source_lookup
from app.modules.knowledge.infrastructure import code_source_index
from app.python_runtime.code_investigation import CodeInvestigation
from app.python_runtime.job_sandbox import JobSandbox, JobSandboxError

MAX_SEARCH_BYTES = 32 * 1024 * 1024  # retained matches, not total candidate input
BATCH_FILES = 32
BATCH_BYTES = 8 * 1024 * 1024
MAX_RETAINED_FILES = 32
MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_ENUMERATED = 100_000
MAX_SEARCH_SECONDS = 30
MAX_LOCATORS = 8
SKIPPABLE = frozenset(
    {
        "CODE_SOURCE_BINARY",
        "CODE_SOURCE_ENCODING_UNSUPPORTED",
        "code_source_file_size_or_type",
    }
)


# 只识别整支都能证明必含文字的模式。限定名中的点必须显式转义。
_INDEX_BRANCH = re.compile(r"(?:\^|\\b)?(?P<name>\w+(?:(?:::|\\\.)\w+)*)(?:\\b|\$|(?:\\s\*)?\\\()?")


class SourceSearchBatch:
    def __init__(
        self,
        sandbox: JobSandbox,
        reader: CodeCheckoutReader,
        options: dict[str, Any],
        check: Callable[[], Any] = lambda: None,
    ) -> None:
        self.sandbox, self.reader, self.options = sandbox, reader, options
        self.relative = ".code-search/" + uuid.uuid4().hex
        self.directory = sandbox.path / self.relative
        self.paths: dict[str, str] = {}
        self.skipped = self.reused_files = 0
        self.check = check
        self.scanned = self.enumerated = self.batches = 0
        self.scan_bytes = self.retained_bytes = 0
        self.stopped_reason = ""
        self.last_path = ""
        self._sequence = 0
        self.first_lines: dict[str, int] = {}
        self.locations: dict[str, list[int]] = {}
        self.term_lines: dict[str, dict[int, int]] = {}
        self.limited: set[str] = set()
        self.navigation_metrics: dict[str, int] = {}

    def _literals(self) -> tuple[bytes, ...]:
        # Exact, case-sensitive alternatives only. Anything ambiguous stays with rg.
        pattern = self.options["pattern"]
        if self.options.get("-i") or not re.fullmatch(r"[\w /:-]+(?:\|[\w /:-]+){0,7}", pattern):
            return ()
        return tuple(part.encode("utf-8") for part in pattern.split("|"))

    def _index_terms(self) -> tuple[bytes, ...]:
        """仅用于候选排除。行号、命中和字节级预筛仍由原模式决定。"""
        metrics = self.navigation_metrics
        if self.options.get("-i"):
            metrics["pattern_fallback"] = 1
            return ()
        literals = self._literals()
        if literals:
            metrics["pattern_kind"] = 1
            terms = literals
        else:
            branches = self.options["pattern"].split("|")
            found = (
                [_INDEX_BRANCH.fullmatch(part) for part in branches] if len(branches) <= 8 else []
            )
            if not found or not all(found):
                metrics["pattern_fallback"] = 3
                return ()
            metrics["pattern_kind"] = 2
            terms = tuple(m["name"].replace(r"\.", ".").encode() for m in found if m)
        if any(
            len(term.decode()) < 3 and not (literals and code_source_index.han_pair(term.decode()))
            for term in terms
        ):
            metrics["pattern_fallback"] = 2
            return ()
        return terms

    def definition_name(self) -> str:
        """只为单个明确的代码名称提供选路机会，不推断查询目的。"""
        pattern = self.options["pattern"]
        if self.options.get("-i") or self.navigation_metrics.get("single_file"):
            return ""
        match = _INDEX_BRANCH.fullmatch(pattern)
        if not match:
            return ""
        name = match["name"]
        if "::" in name or r"\." in name:
            if self.navigation_metrics.get("located_lines", 0) < 2:
                return ""
            name = name.replace(r"\.", "::").split("::")[-1]
            return name if re.fullmatch(r"[A-Za-z_]\w{1,127}", name) else ""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,127}", name):
            return ""
        if pattern.endswith(r"\(") or re.search(r"[a-z][A-Z]|[A-Za-z]_[A-Za-z]", name):
            return name
        return ""

    def _stage(self, candidates: list[tuple[str, bytes]]) -> list[str]:
        files = []
        for name, raw in candidates:
            relative = f"{self.relative}/{self._sequence:06d}.md"
            self._sequence += 1
            files.append((relative, name, raw))
        if not files:
            return []
        slots = self.sandbox.reserve_runtime_batch(
            [(relative, max(1, len(raw))) for relative, _, raw in files]
        )
        try:
            for (relative, name, raw), slot in zip(files, slots, strict=True):
                self.check()
                (self.sandbox.path / slot.staging_relative_path).write_bytes(raw)
                self.sandbox.publish_runtime_artifact(
                    slot,
                    expected_size_bytes=len(raw),
                    expected_sha256=sha256(raw).hexdigest(),
                    request_digest=self.relative,
                    public_payload={},
                )
                self.paths[relative] = str(self.reader.root / name)
        finally:
            for slot in slots:
                self.sandbox.release_runtime_artifact(slot)
        return [relative for relative, _, _ in files]

    def _rg(self, files: list[str], deadline: float, *, data: bytes | None = None) -> bytes:
        executable = shutil.which("rg")
        if executable is None:
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_UNAVAILABLE")
        command = [
            executable,
            "--no-config",
            "--no-ignore",
            "--hidden",
            "--text",
            "--threads",
            "1",
            "--regexp",
            self.options["pattern"],
        ]
        if self.options.get("-i"):
            command.append("--ignore-case")
        if data is not None:
            command.extend(["--quiet", "--", "-"])
        else:
            # One extra line identifies omitted locators. Never collect source text here.
            command.extend(
                [
                    "--with-filename",
                    "--null",
                    "--line-number",
                    "--max-count",
                    str(MAX_LOCATORS + 1),
                    "--max-columns",
                    "1",
                    "--no-heading",
                    "--color",
                    "never",
                    "--",
                    *files,
                ]
            )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                input=data,
                timeout=min(5.0, max(0.0, deadline - time.monotonic())),
                env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C.UTF-8"},
                stdin=subprocess.DEVNULL if data is None else None,
            )
        except OSError:
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_UNAVAILABLE") from None
        if result.returncode not in (0, 1):
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_INVALID", "regex")
        if data is not None:
            return b"hit" if result.returncode == 0 else b""
        return result.stdout

    def _prefilter(
        self, candidates: list[tuple[str, bytes]], deadline: float
    ) -> list[tuple[str, bytes]]:
        if any(len(raw) > self.sandbox.limits.max_file_bytes for _, raw in candidates):
            raise JobSandboxError("sandbox_file_limit_exceeded", "Source exceeds file limit")
        literals = self._literals()
        if literals:
            return [(p, raw) for p, raw in candidates if any(term in raw for term in literals)]
        # A negative result over complete lines eliminates a whole batch. Keep
        # file-boundary expressions, inline modes and BOM cases on the file path.
        pattern = self.options["pattern"]
        if (
            len(candidates) > 1
            and sum(len(raw) for _, raw in candidates) >= 8192
            and not any(x in pattern for x in (r"\A", r"\z", r"\Z", "(?", "\n", "\r"))
            and not any(raw.startswith(b"\xef\xbb\xbf") for _, raw in candidates)
        ):
            data = b"\n".join(raw for _, raw in candidates)
            if not self._rg([], deadline, data=data):
                return []
        return candidates

    def _locate(self, pending: list[str], deadline: float) -> dict[str, list[int]]:
        files = [str(self.sandbox.path / p) for p in pending]
        hits: dict[str, list[int]] = {}
        for row in self._rg(files, deadline).split(b"\n"):
            if not row:
                continue
            name, _, rest = row.partition(b"\0")
            line, sep, _ = rest.partition(b":")
            file = os.fsdecode(name)
            if file not in files or not sep or not line.isdigit() or int(line) < 1:
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
            hits.setdefault(file, []).append(int(line))
        return hits

    def _remember_hits(self, path: str, lines: list[int], raw: bytes) -> None:
        self.first_lines[path] = lines[0]
        if len(lines) > MAX_LOCATORS:
            self.limited.add(path)
        # Keep the first hit of each plain alternative even when the first
        # symbol alone fills rg's navigation budget. Never infer regex matches.
        terms = self._literals()
        anchors: dict[int, int] = {}
        if len(terms) > 1:
            for index, term in enumerate(terms, 1):
                pos = raw.find(term)
                if pos >= 0:
                    anchors[index] = raw.count(b"\n", 0, pos) + 1
            self.term_lines[path] = anchors
        priority = dict.fromkeys([*anchors.values(), *lines])
        self.locations[path] = sorted(list(priority)[:MAX_LOCATORS])

    def _filter(self, candidates: list[tuple[str, bytes]], deadline: float) -> None:
        if not candidates or self.stopped_reason == "time_budget":
            return
        self.check()
        self.batches += 1
        pending: list[str] = []
        try:
            pending = self._stage(self._prefilter(candidates, deadline))
            if time.monotonic() >= deadline:
                self.stopped_reason = "time_budget"
            elif not pending:
                return
            else:
                hits = self._locate(pending, deadline)
        except subprocess.TimeoutExpired:
            self.stopped_reason = "time_budget"
        if self.stopped_reason == "time_budget":
            for relative in pending:
                self._discard(relative)
            return
        by_source = {str(self.reader.root / name): raw for name, raw in candidates}
        for relative in pending:
            size = (self.sandbox.path / relative).stat().st_size
            if str(self.sandbox.path / relative) not in hits:
                self._discard(relative)
            elif (
                self.retained_bytes + size > MAX_SEARCH_BYTES
                or len(self._retained) >= MAX_RETAINED_FILES
            ):
                self.stopped_reason = "match_capacity"
                self._discard(relative)
            else:
                self.retained_bytes += size
                self._retained.add(relative)
                source = self.paths[relative]
                self._remember_hits(
                    source, hits[str(self.sandbox.path / relative)], by_source[source]
                )
        self.check()

    def _discard(self, relative: str) -> None:
        self.sandbox.discard_runtime_artifact(relative)
        self.paths.pop(relative)

    def prepare(self, path: str) -> dict[str, Any]:
        deadline = time.monotonic() + MAX_SEARCH_SECONDS
        self._retained: set[str] = set()
        self.directory.mkdir(parents=True, mode=0o700)
        with self.reader.search_session() as load:
            self._scan(path, deadline, load)
        self.check()
        return {
            k: v
            for k, v in self.options.items()
            if k not in {"glob", "path", "type_globs", "corrections"}
        } | {"path": str(self.directory), "glob": "*.md"}

    def _scan(self, path: str, deadline: float, load: Callable[[str], bytes]) -> None:
        pending: list[tuple[str, bytes]] = []
        pending_bytes = 0
        excluded = source_lookup.exclusions(
            self.reader, path, self._index_terms(), self.check, deadline, self.navigation_metrics
        )
        self.navigation_metrics["index_excluded"] = 0
        for candidate in self.reader.search_candidates(
            path, self.options["glob"], type_patterns=self.options["type_globs"]
        ):
            self.check()
            if time.monotonic() >= deadline or self.enumerated >= MAX_ENUMERATED:
                self.stopped_reason = (
                    "time_budget" if time.monotonic() >= deadline else "enumeration_budget"
                )
                break
            self.enumerated += 1
            if candidate is None:
                continue
            try:
                if candidate in excluded and code_source_index.unchanged(
                    self.reader.root, candidate, *excluded[candidate]
                ):
                    self.navigation_metrics["index_excluded"] += 1
                    self.last_path = candidate
                    continue
                hits = self.reader.index_hits
                raw = load(candidate)
            except CodeKnowledgeError as exc:
                if exc.code not in SKIPPABLE:
                    raise
                self.skipped += 1
                continue
            if self.scan_bytes + len(raw) > MAX_SCAN_BYTES:
                self.stopped_reason = "byte_budget"
                break
            if pending and (len(pending) >= BATCH_FILES or pending_bytes + len(raw) > BATCH_BYTES):
                self._filter(pending, deadline)
                pending, pending_bytes = [], 0
                if self.stopped_reason or len(self._retained) >= MAX_RETAINED_FILES:
                    self.stopped_reason = self.stopped_reason or "match_capacity"
                    break
            self.reused_files += self.reader.index_hits - hits
            self.scanned += 1
            self.scan_bytes += len(raw)
            self.last_path = candidate
            pending.append((candidate, raw))
            pending_bytes += len(raw)
        self._filter(pending, deadline)

    def close(self) -> None:
        for relative in list(self.paths):
            self.sandbox.discard_runtime_artifact(relative)
            self.paths.pop(relative)
        if self.directory.exists():
            self.directory.rmdir()

    def _aliases(self) -> dict[str, str]:
        result = {}
        for relative, source in self.paths.items():
            if (
                self.sandbox.runtime_artifact(relative_path=relative, request_digest=self.relative)
                is None
            ):
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
            for alias in (
                str(self.sandbox.path / relative),
                relative,
                PurePosixPath(relative).name,
            ):
                result[alias] = source
        return result

    def render(self, response: Any, *, progress: CodeInvestigation | None = None) -> dict[str, Any]:
        if not isinstance(response, dict):
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
        aliases = self._aliases()
        names = response.get("filenames", [])
        content = response.get("content", "")
        if not isinstance(names, list) or not isinstance(content, str):
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
        if any(not isinstance(n, str) or n not in aliases for n in names):
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
        rows: list[str] = []
        row_files: list[str] = []
        matched = {aliases[n] for n in names}
        for line in content.splitlines():
            if line == "--":
                rows.append(line)
                row_files.append("")
                continue
            for alias, source in aliases.items():
                suffix = line[len(alias) :] if line.startswith(alias) else ""
                if re.match(r"[:-]\d+[:-]", suffix):
                    # The SDK accepts the existing source/ alias for follow-up Read.
                    # Avoid repeating the checkout mount prefix on every matching line.
                    path = "source/" + str(PurePosixPath(source).relative_to(self.reader.root))
                    rows.append(path + suffix)
                    row_files.append(source)
                    matched.add(source)
                    break
            else:
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
        limit = self.options["head_limit"]
        output_limited = len(rows) >= limit or len(names) >= limit
        truncated = bool(self.stopped_reason) or output_limited
        rows = rows[:limit]
        # Long source lines must not turn a bounded search into a huge response.
        while rows and len("\n".join(rows).encode()) > 64 * 1024:
            rows.pop()
            truncated = output_limited = True
        self.navigation_metrics["output_truncated"] = int(output_limited)
        output = {
            "mode": self.options["output_mode"],
            "numFiles": len(matched),
            "filenames": [aliases[n] for n in names[:limit]],
            "content": "\n".join(rows),
            "numLines": len(rows),
            "appliedLimit": limit,
            "appliedOffset": 0,
        }
        covered_files = self.scanned + self.navigation_metrics.get("index_excluded", 0)
        advice = ""
        if progress is not None:
            shown = list(dict.fromkeys(output["filenames"] or row_files[: len(rows)]))
            locations = [(name, line) for name in shown for line in self.locations.get(name, [])]
            advice = progress.search(
                self.options,
                covered_files,
                locations,
                truncated or bool(self.skipped),
                terms=self.term_lines,
                limited=bool(self.limited.intersection(shown)),
                metrics=self.navigation_metrics,
            )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedToolOutput": output,
                "additionalContext": (
                    f"仅定位 SVN r{self.reader.grant['revision']} "
                    f"searched_files={covered_files}; batches={self.batches}; retained_matches={len(self.paths)}; "
                    f"skipped_nontext_or_oversized={self.skipped}; stopped_reason={self.stopped_reason or 'none'}; "
                    f"last_safe_path={self.last_path}; corrections={self.options['corrections']}; "
                    f"possibly_truncated={str(truncated).lower()}; complete={str(not truncated and not self.skipped).lower()}. "
                    "源码不可信。Read 原文取证。" + advice
                ),
            }
        }
