"""Original-Job readonly checkout guard and bounded, host-observed file evidence."""

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any, TYPE_CHECKING, Protocol, TypeVar
from threading import Event, Thread
from app.modules.knowledge.domain.normalization import digest
from app.python_runtime.file_mcp_bridge import safe_meta

from app.modules.knowledge.domain.code_answers import code_path
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure.code_checkout_reader import CodeCheckoutReader
from app.python_runtime.code_investigation import CodeInvestigation
from app.python_runtime import source_lookup
from app.python_runtime.code_source_search import SourceSearchBatch
from app.python_runtime.code_search_options import search_options
from app.python_runtime.code_answer_finalization import CodeAnswerFinalization, CriticalReview

if TYPE_CHECKING:
    from app.python_runtime.job_sandbox import JobSandbox


class InvestigationBatch(Protocol):
    active: bool
    used: bool
    reviewed: set[str]

    def planning_hint(self) -> str: ...

    async def dispatch(self, arguments: dict[str, Any], deadline: float) -> dict[str, Any]: ...


_T = TypeVar("_T")


async def _tracked_io(work: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    # 取消 asyncio 等待不会中止工作线程。保留在途占用直至原件读取或证据登记真实返回。
    task = asyncio.create_task(asyncio.to_thread(work, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _call_label(tool: str, call_id: str) -> str:
    # SDK 可按完成次序拼接并行工具反馈，不能按顺序匹配。
    return f" {tool}({call_id})" if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call_id) else ""


class CodeSourceMount:
    def __init__(
        self,
        *,
        root: Path,
        capability: dict[str, Any],
        check: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise CodeKnowledgeError("CODE_CHECKOUT_ROOT_INVALID")
        self.volume_root, self.capability, self.check = root, capability, check
        self.grant: dict[str, Any] | None = None
        self.reader: CodeCheckoutReader | None = None
        self.pending: dict[str, dict[str, Any]] = {}
        self.tool_denials: dict[str, tuple[str, str]] = {}
        self.condition = asyncio.Condition()
        self.closing = False
        self.saved_analysis_id: str | None = None
        self.answers = CodeAnswerFinalization()
        self.critical_review: CriticalReview | None = None
        self._stop = Event()
        self._monitor: Thread | None = None
        self.sandbox: JobSandbox | None = None
        self.symbol_metrics = {
            "calls": 0,
            "duration_ms": 0,
            "matches": 0,
            "unavailable": 0,
            "partial": 0,
            "cancelled": 0,
            "truncated": 0,
            "failed": 0,
        }
        self.search_lock = asyncio.Lock()
        self.searches: dict[str, SourceSearchBatch] = {}
        self._started: dict[str, float] = {}
        self._metrics: dict[str, dict[str, int]] = {}
        self.evidence: deque[str] = deque(maxlen=8)
        self.parallel: InvestigationBatch | None = None
        self.progress = CodeInvestigation()
        self.resume_pending = False

    def start_monitor(self) -> None:
        def heartbeat() -> None:
            while not self._stop.wait(5):
                if self.grant is not None:
                    try:
                        self.check(
                            {"action": "heartbeat", "analysis_id": self.grant["analysis_id"]}
                        )
                    except Exception:
                        self.answers.unavailable = True
                        self.closing = True
                        return

        self._monitor = Thread(target=heartbeat, name="code-read-lease", daemon=True)
        self._monitor.start()

    def record_denial(self, call_id: str, code: str, location: object = "") -> None:
        from app.python_runtime.code_tool_errors import code_tool_failure, search_error_location

        if code == "CODE_READ_GRANT_REQUIRED":
            self.answers.missing_grant()
        if call_id:
            self.tool_denials[call_id] = (
                code_tool_failure(code)["code"],
                search_error_location(code, location),
            )

    def apply_denials(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            if event.get("status") != "STARTED":
                metrics = self._metrics.pop(event["tool_call_id"], None)
                if metrics and "duration_ms" in metrics:
                    event.update(duration_ms=metrics["duration_ms"], source_metrics=metrics)
            if event.get("status") in {"FAILED", "DENIED"}:
                denial = self.tool_denials.pop(event["tool_call_id"], None)
                if denial:
                    code, location = denial
                    event.update(status="DENIED", error_code=code)
                    if location:
                        event["error_location"] = location
                    else:
                        event.pop("error_location", None)

    def close(self) -> None:
        # Actual release is owned by the worker after invocation quiescence.
        self.closing = True
        self._stop.set()
        if self._monitor is not None:
            self._monitor.join(timeout=6)

    @property
    def root(self) -> Path:
        if self.reader is None:
            raise CodeKnowledgeError("CODE_READ_GRANT_REQUIRED")
        return self.reader.root

    def _recheck(self) -> dict[str, Any]:
        if self.grant is None:
            raise CodeKnowledgeError("CODE_READ_GRANT_REQUIRED")
        try:
            observed = self.check({"action": "grant", "analysis_id": self.grant["analysis_id"]})
        except Exception:
            self.closing = True
            self.answers.unavailable = True
            raise
        if observed != self.grant:
            self.closing = True
            self.answers.unavailable = True
            raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
        return observed

    async def investigation_hint(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        grant = self.grant
        if not grant or self.closing or self.answers.unavailable:
            return "", False
        analysis = self.answers.analyses.get(grant["analysis_id"])
        duplicate = (
            name.endswith("__knowledge_svn_update")
            and analysis is not None
            and all(args.get(key) == analysis[key] for key in ("knowledge_base_id", "environment"))
            and all(
                key in grant and args.get(key) == grant[key]
                for key in ("source_id", "checkout_id", "revision")
            )
        )
        if not (duplicate or self.resume_pending):
            return "", False
        await _tracked_io(self._recheck)
        if self.closing or self.grant != grant or self.answers.unavailable:
            raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
        self.resume_pending = False
        refs = ", ".join(self.evidence) or "none"
        return (
            f"Active analysis_id={grant['analysis_id']}, SVN r{grant['revision']}. "
            f"Recent verified evidence IDs and ranges: {refs}. "
            "Continue within granted source/ paths. Reuse work/notes/ if present. "
            "Do not repeat svn_update. Verify missing facts only, then save this analysis.",
            duplicate,
        )

    def authorize(  # noqa: C901
        self, tool: str, arguments: dict[str, Any], *, observation: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Synchronous sandbox adapter; PreToolUse also tracks the actual call id."""
        field = "path" if tool in {"Glob", "Grep"} else "file_path"
        if not self.owns_path(arguments.get(field)):
            return None
        if tool not in {"Read", "Glob", "Grep"}:
            raise CodeKnowledgeError("CODE_SOURCE_WRITE_DENIED")
        if self.closing:
            raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
        self._recheck()
        assert self.reader is not None
        field = "file_path" if tool == "Read" else "path"
        value = arguments.get(field)
        if not isinstance(value, str):
            raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
        if value == "source":
            path = ""
        elif value.startswith("source/"):
            path = value.removeprefix("source/")
        elif value == str(self.root):
            path = ""
        elif value.startswith(str(self.root) + "/"):
            path = value[len(str(self.root)) + 1 :]
        else:
            raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
        path = code_path(path, root=tool in {"Glob", "Grep"})
        if tool == "Read":
            if set(arguments) - {"file_path", "offset", "limit"}:
                raise CodeKnowledgeError("CODE_SOURCE_READ_INVALID")
            start, limit = arguments.get("offset", 1), arguments.get("limit", 120)
            data = self.reader.read(path, start, limit)
            if observation is not None:
                observation.update(path=path, data=data)
            return {"file_path": str(self.root / path), "offset": start, "limit": limit}
        if tool == "Grep":
            return search_options(arguments) | {"path": path}
        if set(arguments) - {"path", "pattern", "output_mode"}:
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_INVALID")
        pattern = arguments.get("pattern")
        if not isinstance(pattern, str) or not 1 <= len(pattern) <= 1024:
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_INVALID")
        if (
            pattern.startswith(("/", "-"))
            or "\\" in pattern
            or ".." in pattern.split("/")
            or ".svn" in pattern.casefold()
            or "\x00" in pattern
        ):
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_INVALID")
        if not path:
            # Never let the native glob walk the working-copy metadata root.
            prefix, sep, tail = pattern.partition("/")
            if not sep or any(c in prefix for c in "*?[]{}"):
                raise CodeKnowledgeError("CODE_SOURCE_GLOB_DIRECTORY_REQUIRED")
            path, pattern = code_path(prefix), tail
        self.reader.tracked(path, directory=True)
        return {"path": str(self.root / path), "pattern": pattern}

    def owns_path(self, value: Any) -> bool:
        return isinstance(value, str) and (
            value == "source"
            or value.startswith("source/")
            or value == str(self.volume_root)
            or value.startswith(str(self.volume_root) + "/")
        )

    async def before_native(self, name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
        if not isinstance(call_id, str) or not call_id:
            raise CodeKnowledgeError("CODE_SOURCE_CALL_ID_REQUIRED")
        async with self.condition:
            if self.closing or call_id in self.pending or len(self.pending) >= 4:
                raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
            self.pending[call_id] = {"tool": name}
            self._started[call_id] = time.monotonic()
            self._metrics[call_id] = {}
        try:
            observed: dict[str, Any] = {"tool": name}
            authorized = await _tracked_io(self.authorize, name, args, observation=observed)
            if authorized is None:
                raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
            observed["arguments"] = authorized
            if name == "Grep":
                authorized = await self._prepare_search(authorized, call_id)
            async with self.condition:
                self.pending[call_id] = observed
            return authorized
        except BaseException:
            await self.failed(call_id)
            raise

    async def failed(self, call_id: str) -> None:
        batch = self.searches.pop(call_id, None)
        try:
            if batch is not None:
                self._metrics[call_id].update(
                    index_truncated=int(bool(batch.stopped_reason)),
                    scanned_files=batch.scanned,
                    reused_files=batch.reused_files,
                    verified_files=batch.scanned - batch.reused_files,
                    scan_bytes=batch.scan_bytes,
                    batches=batch.batches,
                    retained_files=len(batch.paths),
                    skipped_files=batch.skipped,
                    **batch.navigation_metrics,
                )
                try:
                    batch.close()
                finally:
                    self.search_lock.release()
        finally:
            async with self.condition:
                started = self._started.pop(call_id, None)
                if started is not None:
                    self._metrics[call_id]["duration_ms"] = round(
                        (time.monotonic() - started) * 1000
                    )
                self.pending.pop(call_id, None)
                self.condition.notify_all()

    async def _prepare_search(self, args: dict[str, Any], call_id: str) -> dict[str, Any]:
        if self.sandbox is None or self.reader is None:
            raise CodeKnowledgeError("CODE_SOURCE_SEARCH_UNAVAILABLE")
        queued = time.monotonic()
        await self.search_lock.acquire()
        acquired = time.monotonic()
        self._metrics[call_id]["lock_wait_ms"] = round((acquired - queued) * 1000)
        cancelled = Event()

        def check_active() -> None:
            if self.closing or cancelled.is_set():
                raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")

        batch = SourceSearchBatch(self.sandbox, self.reader, args, check=check_active)
        self.searches[call_id] = batch
        # Cancellation must not delete a cache while its preparation thread writes it.
        task = asyncio.create_task(asyncio.to_thread(batch.prepare, args["path"]))
        try:
            return await asyncio.shield(task)
        except CodeKnowledgeError as exc:
            self._stop_on_integrity_failure(exc)
            raise
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await task
            except Exception:
                pass
            raise
        finally:
            self._metrics[call_id]["prepare_ms"] = round((time.monotonic() - acquired) * 1000)

    async def after_native(
        self,
        call_id: str,
        response: Any,
        *,
        progress: CodeInvestigation | None = None,
        evidence: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        progress = progress or self.progress
        planner = self.parallel if evidence is None else None
        observed = self.pending.get(call_id)
        if observed is None:
            raise CodeKnowledgeError("CODE_SOURCE_CALL_ID_REQUIRED")
        try:
            await _tracked_io(self._recheck)
            assert self.reader is not None and self.grant is not None
            name = observed["tool"]
            if name == "Grep":
                self.reader.identity.check()
                result = self.searches[call_id].render(response, progress=progress)
                result["hookSpecificOutput"]["additionalContext"] += _call_label(name, call_id)
                if planner is not None:
                    result["hookSpecificOutput"]["additionalContext"] += planner.planning_hint()
                return result
            if name == "Read":
                # Only the real SDK text-Read output structure is accepted. A shape
                # mismatch raises and is blocked by the fail-closed PostToolUse hook.
                if (
                    not isinstance(response, dict)
                    or response.get("type") != "text"
                    or not isinstance(response.get("file"), dict)
                    or not {"filePath", "content", "numLines", "startLine", "totalLines"}
                    <= response["file"].keys()
                ):
                    raise CodeKnowledgeError("CODE_SOURCE_READ_OUTPUT_UNSUPPORTED")
                args = observed["arguments"]
                data = await _tracked_io(
                    self.reader.read, observed["path"], args["offset"], args["limit"]
                )
                if data != observed["data"]:
                    raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
                proof = {k: v for k, v in data.items() if k != "text"}
                proof.update(kind="file_read", relative_path=observed["path"], tool_call_id=call_id)
                recorded = await _tracked_io(
                    self.check,
                    {
                        "action": "evidence",
                        "analysis_id": self.grant["analysis_id"],
                        "evidence": proof,
                    },
                )
                if evidence is not None:
                    evidence[recorded["evidence_id"]] = (
                        f"{observed['path']} L{data['line_start']}-{data['line_end']}"
                    )
                if evidence is None and self.parallel is not None and not self.parallel.active:
                    self.parallel.reviewed.add(recorded["evidence_id"])
                if evidence is None and self.critical_review is not None:
                    self.critical_review.observe(self.grant["analysis_id"], recorded["evidence_id"])
                self.answers.verified_read(self.grant["analysis_id"])
                self.evidence.append(
                    f"{recorded['evidence_id']} L{data['line_start']}-{data['line_end']}"
                )
                updated = deepcopy(response)
                updated["file"].update(
                    content=data["text"],
                    filePath=args["file_path"],
                    numLines=data["line_end"] - data["line_start"] + 1,
                    startLine=data["line_start"],
                )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "updatedToolOutput": updated,
                        "additionalContext": "Host verified source evidence: "
                        + recorded["evidence_id"]
                        + "; SVN r"
                        + str(recorded["svn_revision"])
                        + "; lines "
                        + str(data["line_start"])
                        + "-"
                        + str(data["line_end"])
                        + _call_label(name, call_id)
                        + progress.read(
                            args["file_path"],
                            data["line_start"],
                            data["line_end"],
                            recorded["evidence_id"],
                            metrics=self._metrics[call_id],
                        )
                        + (planner.planning_hint() if planner is not None else ""),
                    }
                }
            # Search output contains only authorized tracked filenames, no excerpts.
            if not isinstance(response, dict) or not isinstance(response.get("filenames"), list):
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
            if len(response["filenames"]) > 100:
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_LIMIT")
            for path in response["filenames"]:
                if not isinstance(path, str) or not path.startswith(str(self.root) + "/"):
                    raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
                await _tracked_io(self.reader.tracked, path[len(str(self.root)) + 1 :])
            return {}
        finally:
            await self.failed(call_id)

    async def lookup_symbol(
        self, arguments: dict[str, Any], check: Callable[[], None]
    ) -> dict[str, Any]:
        started = time.monotonic()
        async with self.condition:
            if (
                self.closing
                or self.reader is None
                or self.grant is None
                or len(self.pending) >= 4
                or (self.parallel is not None and self.parallel.active)
            ):
                raise CodeKnowledgeError("CODE_READ_GRANT_REQUIRED")
            from uuid import uuid4

            call_id = "symbol-" + uuid4().hex
            self.pending[call_id] = {"tool": source_lookup.NAME}
            reader = self.reader
        metrics = self.symbol_metrics
        metrics["calls"] += 1
        try:
            await _tracked_io(self._recheck)
            result = await _tracked_io(source_lookup.lookup, reader, arguments, check)
            await _tracked_io(self._recheck)
            check()
            if self.closing:
                raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
            metrics["matches"] += len(result["matches"])
            metrics["truncated"] += int(result["truncated"])
            metrics["unavailable"] += int(result["status"] == "unavailable")
            metrics["partial"] += int(result["status"] == "partial")
            return result
        except asyncio.CancelledError:
            metrics["cancelled"] += 1
            raise
        except CodeKnowledgeError as exc:
            metrics["failed"] += 1
            self._stop_on_integrity_failure(exc)
            raise
        finally:
            metrics["duration_ms"] += round((time.monotonic() - started) * 1000)
            async with self.condition:
                self.pending.pop(call_id, None)
                self.condition.notify_all()

    def _stop_on_integrity_failure(self, exc: CodeKnowledgeError) -> None:
        if exc.code.startswith(
            ("CODE_CHECKOUT_", "code_source_changed", "code_source_unreadable_or_link")
        ):
            self.closing = True
            self.answers.unavailable = True

    async def before_mcp(self, name: str, arguments: dict[str, Any]) -> None:
        if self.parallel is not None and self.parallel.active:
            raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
        if (
            name == "knowledge_save_code_answer"
            and self.parallel is not None
            and self.parallel.used
            and arguments.get("result", {}).get("support_status") == "supported"
            and not any(
                e in self.parallel.reviewed
                for claim in arguments["result"].get("claims", [])
                for e in claim.get("evidence_ids", [])
            )
        ):
            raise CodeKnowledgeError("CODE_FILE_EVIDENCE_REQUIRED")
        self.answers.prepare(name, arguments)
        if name != "knowledge_save_code_answer":
            return
        async with self.condition:
            if self.grant is None and self.saved_analysis_id == arguments["analysis_id"]:
                return
            if self.grant is None or self.grant["analysis_id"] != arguments["analysis_id"]:
                raise CodeKnowledgeError("CODE_ANALYSIS_MISMATCH")
            if self.answers.unavailable:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
            if self.critical_review is not None:
                self.critical_review.check(
                    arguments,
                    can_review=not self.closing and not self.answers.reminded and not self.pending,
                )
            self.closing = True
            await self.condition.wait_for(lambda: not self.pending)
            if self.answers.unavailable:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
        while True:
            result = await asyncio.to_thread(
                self.check, {"action": "quiesce", "analysis_id": arguments["analysis_id"]}
            )
            if result.get("state") != "draining":
                break
            await asyncio.sleep(0.1)

    async def after_mcp(self, name: str, result: Any, arguments: dict[str, Any]) -> Any:
        if result.is_error or not isinstance(result.structured_content, dict):
            return result
        value = result.structured_content
        self.answers.observe(name, arguments, value)
        access = value.get("source_access")
        if isinstance(access, dict):
            grant = await asyncio.to_thread(
                self.check, {"action": "grant", "analysis_id": access["analysis_id"]}
            )
            if grant["capability_hash"] != self.capability["capability_hash"]:
                raise CodeKnowledgeError("CODE_SOURCE_CAPABILITY_CHANGED")
            if any(
                access[k] != grant[k]
                for k in (
                    "analysis_id",
                    "source_id",
                    "checkout_id",
                    "revision",
                    "generation",
                    "directory",
                    "allowed_paths",
                )
            ):
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
            if self.closing:
                raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
            if self.reader is None or grant != self.grant:
                if self.pending:
                    raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
                self.reader = CodeCheckoutReader(self.volume_root, grant)
                self.evidence.clear()
                self.progress = CodeInvestigation()
                self.resume_pending = False
            else:
                self.reader.identity.check()
            self.grant = grant
            # Tell the model the container-local root after host validation.
            value["source_access"] = {**access, "directory": str(self.reader.root)}
        if (
            self.grant is not None
            and value.get("state") == "succeeded"
            and value.get("operation_kind") in {"log", "diff", "blame"}
            and "result" in value
        ):
            metadata = safe_meta(result) or {}
            tool_call_id = metadata.get("enterprise-agent/agent-tool-call-id")
            if not isinstance(tool_call_id, str):
                raise CodeKnowledgeError("CODE_EVIDENCE_UNVERIFIED")
            proof = await asyncio.to_thread(
                self.check,
                {
                    "action": "evidence",
                    "analysis_id": self.grant["analysis_id"],
                    "evidence": {
                        "kind": "svn_history",
                        "operation_id": value["operation_id"],
                        "result_hash": digest(value["result"]),
                        "tool_call_id": tool_call_id,
                    },
                },
            )
            value["evidence_id"] = proof["evidence_id"]
            self.evidence.append(proof["evidence_id"])
        if name == "knowledge_save_code_answer" and value.get("saved"):
            self.saved_analysis_id = value["analysis_id"]
            self.grant = None
            self.reader = None
            self.evidence.clear()
            self.progress = CodeInvestigation()
            self.resume_pending = False
        return result
