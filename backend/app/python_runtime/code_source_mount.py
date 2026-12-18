"""Original-Job readonly checkout guard and bounded, host-observed file evidence."""

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any, TYPE_CHECKING, Protocol, TypeVar
from threading import Event, Thread, Lock
from uuid import uuid4
from app.modules.knowledge.domain.normalization import digest
from app.python_runtime.file_mcp_bridge import safe_meta

from app.modules.knowledge.domain.code_answers import code_path
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError
from app.modules.knowledge.infrastructure import code_source_index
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
        self.termination: dict[str, Any] = {}
        self._terminal_lock = Lock()
        self._terminal_sent = False
        self._terminal_at = 0.0
        self.saved_analysis_id: str | None = None
        self.answers = CodeAnswerFinalization()
        self.critical_review: CriticalReview | None = None
        self._stop = Event()
        self._monitor: Thread | None = None
        self.sandbox: JobSandbox | None = None
        self.navigation_metrics = {
            "target_misses": 0,
            "guides": 0,
            "symbol_guides": 0,
            "symbol_suggestions": 0,
            "read_symbol_suggestions": 0,
            "symbol_coverage_hints": 0,
            "resume_hints": 0,
            "glob_directory_denials": 0,
            "glob_same_turn_denials": 0,
            "glob_later_repeat": 0,
            "glob_later_corrected": 0,
        }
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
        self.miss_explained = False
        self.glob_example = ""
        self.symbol_enabled = False
        self.resume_pending = False

    def start_monitor(self) -> None:
        def heartbeat() -> None:
            while not self._stop.wait(5):
                if self.grant is not None and not self.termination:
                    try:
                        self.check(
                            {"action": "heartbeat", "analysis_id": self.grant["analysis_id"]}
                        )
                    except Exception:
                        self.terminate("CODE_SOURCE_GRANT_CHANGED", "heartbeat")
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

    def terminate(self, code: str, phase: str) -> None:
        from app.shared.knowledge_tool_errors import SOURCE_STOP_REASONS

        with self._terminal_lock:
            if self.termination:
                return
            self._terminal_at = time.monotonic()
            self.termination.update(
                reason=code if code in SOURCE_STOP_REASONS else "CODE_SOURCE_GRANT_CHANGED",
                phase=phase,
                local_denials=0,
                local_save_denials=0,
                last_denial_ms=None,
            )
            self.closing = True
            self.answers.unavailable = True
            self.answers.missing_grant()

    def require_active(self, *, save: bool = False) -> None:
        if self.termination:
            with self._terminal_lock:
                self.termination["local_denials"] += 1
                self.termination["local_save_denials"] += int(save)
                self.termination["last_denial_ms"] = round(
                    (time.monotonic() - self._terminal_at) * 1000
                )
            raise CodeKnowledgeError("CODE_SOURCE_INVESTIGATION_STOPPED")

    def _recheck(self) -> dict[str, Any]:
        self.require_active()
        if self.grant is None:
            raise CodeKnowledgeError("CODE_READ_GRANT_REQUIRED")
        try:
            observed = self.check({"action": "grant", "analysis_id": self.grant["analysis_id"]})
        except Exception:
            self.terminate("CODE_SOURCE_GRANT_CHANGED", "grant")
            raise
        if observed != self.grant:
            self.terminate("CODE_SOURCE_GRANT_CHANGED", "grant")
            raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
        self.require_active()
        return observed

    @staticmethod
    def _glob_example(reader: CodeCheckoutReader) -> str:
        paths = reader.grant["allowed_paths"]
        if len(paths) != 1 or not paths[0] or not re.fullmatch(r"[\w./ -]{1,160}", paths[0]):
            return ""
        path = code_path(paths[0])
        if not (reader.root / path).is_dir():
            return ""
        reader.tracked(path, directory=True)
        return f'参数示例 Glob(path="source/{path}", pattern="**/*.cpp")。'

    def navigation_guide(self, *, symbols: bool) -> str:
        if self.grant is None or self.closing or self.answers.unavailable:
            return ""
        self.symbol_enabled = symbols
        self.navigation_metrics["guides"] += 1
        self.navigation_metrics["symbol_guides"] += int(symbols)
        route = (
            f"已知精确名称且仍需找定义，优先用 {source_lookup.SDK_NAME}(name)，同名可按 scope、path 消歧。"
            if symbols
            else ""
        )
        return (
            route + "查业务文案或实际引用用授权范围内的 Grep。已知行段直接 Read。"
            "定位候选不能作证，核验实际入口、例外和失败路径。"
            "Glob 的 path 必填已确认的授权子目录，pattern 只填相对模式。"
            + (self.glob_example or "目录不明时先受限 Grep 或 Read 已知文件，不猜目录。")
        )

    async def _validate_hint(self, grant: dict[str, Any]) -> None:
        # 提示核验也须在保存前排空，但不额外消耗模型工具调用。
        key = "hint-" + uuid4().hex
        async with self.condition:
            if self.closing or self.grant is not grant or self.answers.unavailable:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
            self.pending[key] = {"tool": "hint"}
        try:
            await _tracked_io(self._recheck)
        finally:
            async with self.condition:
                self.pending.pop(key, None)
                self.condition.notify_all()
        if self.closing or self.grant is not grant or self.answers.unavailable:
            raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")

    async def mcp_context(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "knowledge_search" and not self.answers.unavailable:
            guide = self.progress.take_mcp_hint(name, args)
            if guide:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": guide,
                    }
                }
        if not self.grant or self.closing or self.answers.unavailable:
            return {}
        hint = self.progress.take_mcp_hint(name, args)
        if not hint:
            return {}
        await self._validate_hint(self.grant)
        if name == source_lookup.NAME:
            self.navigation_metrics["symbol_coverage_hints"] += 1
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": hint}}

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
        if not duplicate:
            if not self.resume_pending or name not in {
                "Read",
                "Glob",
                "Grep",
                source_lookup.SDK_NAME,
            }:
                return "", False
            if name != source_lookup.SDK_NAME and self.sandbox is not None:
                field = "file_path" if name == "Read" else "path"
                target = self.sandbox.normalize_source_alias(name, args).get(field)
                if target is not None and not self.owns_path(target):
                    return "", False
        self.resume_pending = False
        await self._validate_hint(grant)
        refs = ", ".join(self.evidence) or "none"
        return (
            f"Active analysis_id={grant['analysis_id']}, SVN r{grant['revision']}. "
            f"Recent verified evidence IDs and ranges: {refs}. "
            "仅在授权范围继续，不重复更新 SVN。只列近期记录，编号和笔记不能证明业务结论。"
            "同一事实已有充分原文时沿用原引用，优先补缺口。原文不可见、有矛盾或要求复核时重新 Read。",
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
            self.reader.check_target(path)
            data = self.reader.read(path, start, limit)
            if observation is not None:
                observation.update(path=path, data=data)
            return {"file_path": str(self.root / path), "offset": start, "limit": limit}
        if tool == "Grep":
            options = search_options(arguments)
            self.reader.check_target(path)
            return options | {"path": path}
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
        self.reader.check_target(path)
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
            self.require_active()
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
                self.require_active()
                self.pending[call_id] = observed
            return authorized
        except BaseException as exc:
            try:
                if isinstance(exc, CodeKnowledgeError):
                    await self._source_error(exc)
            finally:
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
        try:
            self.require_active()
        except CodeKnowledgeError:
            self.search_lock.release()
            raise
        acquired = time.monotonic()
        self._metrics[call_id]["lock_wait_ms"] = round((acquired - queued) * 1000)
        cancelled = Event()

        def check_active() -> None:
            self.require_active()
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
        if progress is None:
            progress = self.progress if evidence is None else CodeInvestigation()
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
                batch = self.searches[call_id]
                result = batch.render(response, progress=progress)
                symbols = (
                    evidence is None
                    and progress is self.progress
                    and self.symbol_enabled
                    and code_source_index.enabled()
                    and self.grant.get("source_index_sha256")
                    and not self.closing
                    and not self.answers.unavailable
                    and batch.navigation_metrics.get("index_fallback") != 4
                )
                result["hookSpecificOutput"]["additionalContext"] += progress.route_hint(
                    batch.options,
                    batch.navigation_metrics,
                    batch.scanned,
                    observed.get("grep_turn", 0),
                    symbol=batch.definition_name() if symbols else "",
                )
                self.navigation_metrics["symbol_suggestions"] += batch.navigation_metrics.get(
                    "symbol_hint", 0
                )
                result["hookSpecificOutput"]["additionalContext"] += _call_label(name, call_id)
                if planner is not None:
                    result["hookSpecificOutput"]["additionalContext"] += planner.planning_hint()
                self.require_active()
                return result
            if name == "Read":
                return await self._verified_read(call_id, observed, response, progress, evidence)
            # Search output contains only authorized tracked filenames, no excerpts.
            if not isinstance(response, dict) or not isinstance(response.get("filenames"), list):
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_OUTPUT_UNSUPPORTED")
            if len(response["filenames"]) > 100:
                raise CodeKnowledgeError("CODE_SOURCE_SEARCH_LIMIT")
            for path in response["filenames"]:
                if not isinstance(path, str) or not path.startswith(str(self.root) + "/"):
                    raise CodeKnowledgeError("CODE_SOURCE_PATH_DENIED")
                await _tracked_io(self.reader.tracked, path[len(str(self.root)) + 1 :])
            self.require_active()
            turn = observed.get("glob_turn", 0)
            if 0 < progress.last_glob_turn < turn:
                self.navigation_metrics["glob_later_corrected"] += 1
            if not turn or turn > progress.last_glob_turn:
                progress.last_glob_error = ""
                progress.last_glob_turn = 0
            return {}
        except CodeKnowledgeError as exc:
            self._stop_on_integrity_failure(exc)
            raise
        finally:
            await self.failed(call_id)

    async def _verified_read(
        self,
        call_id: str,
        observed: dict[str, Any],
        response: Any,
        progress: CodeInvestigation,
        evidence: dict[str, str] | None,
    ) -> dict[str, Any]:
        assert self.grant is not None and self.reader is not None
        planner = self.parallel if evidence is None else None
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
        data = await _tracked_io(self.reader.read, observed["path"], args["offset"], args["limit"])
        if data != observed["data"]:
            raise CodeKnowledgeError("CODE_CHECKOUT_CHANGED")
        proof = {k: v for k, v in data.items() if k != "text"}
        proof.update(kind="file_read", relative_path=observed["path"], tool_call_id=call_id)
        self.require_active()
        recorded = await _tracked_io(
            self.check,
            {
                "action": "evidence",
                "analysis_id": self.grant["analysis_id"],
                "evidence": proof,
            },
        )
        self.require_active()
        hint = ""
        if (
            evidence is None
            and progress is self.progress
            and self.symbol_enabled
            and code_source_index.enabled()
            and self.grant.get("source_index_sha256")
            and not self.closing
        ):
            hint = progress.visible_call(
                data["text"], observed.get("read_turn", 0), self._metrics[call_id]
            )
            if hint:
                self.navigation_metrics["symbol_suggestions"] += 1
                self.navigation_metrics["read_symbol_suggestions"] += 1
        label = json.dumps("source/" + observed["path"], ensure_ascii=False)
        if len(label) > 180:
            label = "（文件名过长，省略）"
        ref = recorded["evidence_id"]
        if evidence is not None:
            evidence[ref] = f"{observed['path']} L{data['line_start']}-{data['line_end']}"
        else:
            if self.parallel is not None and not self.parallel.active:
                self.parallel.reviewed.add(ref)
            if self.critical_review is not None:
                self.critical_review.observe(self.grant["analysis_id"], ref)
            self.answers.verified_read(self.grant["analysis_id"])
            self.evidence.append(f"{label} L{data['line_start']}-{data['line_end']} {ref}")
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
                + _call_label("Read", call_id)
                + " "
                + label
                + progress.read(
                    args["file_path"],
                    data["line_start"],
                    data["line_end"],
                    recorded["evidence_id"],
                    metrics=self._metrics[call_id],
                )
                + hint
                + (planner.planning_hint() if planner is not None else ""),
            }
        }

    async def lookup_symbol(
        self, arguments: dict[str, Any], check: Callable[[], None]
    ) -> dict[str, Any]:
        started = time.monotonic()
        async with self.condition:
            self.require_active()
            if (
                self.closing
                or self.reader is None
                or self.grant is None
                or len(self.pending) >= 4
                or (self.parallel is not None and self.parallel.active)
            ):
                raise CodeKnowledgeError("CODE_READ_GRANT_REQUIRED")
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
            self.progress.symbol_checked(
                arguments["name"], unavailable=result["status"] == "unavailable"
            )
            self.progress.remember_mcp_hint(
                source_lookup.NAME,
                arguments,
                self.progress.symbol_hint(reader.root, result["matches"]),
            )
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
            await self._source_error(exc)
            raise
        finally:
            metrics["duration_ms"] += round((time.monotonic() - started) * 1000)
            async with self.condition:
                self.pending.pop(call_id, None)
                self.condition.notify_all()

    async def _source_error(self, exc: CodeKnowledgeError) -> None:
        if exc.code == "CODE_SOURCE_TARGET_NOT_FOUND":
            await _tracked_io(self._recheck)
            self.navigation_metrics["target_misses"] += 1
        self._stop_on_integrity_failure(exc)

    def feedback(self, code: str, message: str) -> str:
        if self.termination:
            reason = self.termination["reason"]
            if self._terminal_sent:
                return f"本次调查已停止（{reason}）。"
            self._terminal_sent = True
            return f"{message}（{reason}）。停止本次源码调查，不再读取、重申请或保存。仅交付已获准核实的事实，列出未确认项。"
        if code == "CODE_SOURCE_TARGET_NOT_FOUND":
            if self.miss_explained:
                return "授权范围内未找到指定目标。"
            self.miss_explained = True
        return message

    def _stop_on_integrity_failure(self, exc: CodeKnowledgeError) -> None:
        if exc.code.startswith(
            ("CODE_CHECKOUT_", "code_source_changed", "code_source_unreadable_or_link")
        ):
            self.terminate(exc.code, "source")

    async def before_mcp(self, name: str, arguments: dict[str, Any]) -> None:
        if (
            name.startswith("knowledge_svn_")
            or name in {"knowledge_get_source_operation", "knowledge_save_code_answer"}
            or (name == "knowledge_search" and "svn_revision" in arguments)
        ):
            self.require_active(save=name == "knowledge_save_code_answer")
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
            self.answers.check_coverage(arguments)
            self.closing = True
            await self.condition.wait_for(lambda: not self.pending)
            self.require_active(save=True)
            if self.answers.unavailable:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
        while True:
            self.require_active(save=True)
            result = await asyncio.to_thread(
                self.check, {"action": "quiesce", "analysis_id": arguments["analysis_id"]}
            )
            self.require_active(save=True)
            if result.get("state") != "draining":
                break
            await asyncio.sleep(0.1)

    async def after_mcp(self, name: str, result: Any, arguments: dict[str, Any]) -> Any:
        if result.is_error or not isinstance(result.structured_content, dict):
            return result
        value = result.structured_content
        if name.startswith("knowledge_svn_") or name == "knowledge_get_source_operation":
            self.require_active()
        self.answers.observe(name, arguments, value)
        access = value.get("source_access")
        if isinstance(access, dict):
            await self._install_access(access)
            assert self.reader is not None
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
            self.require_active()
            value["evidence_id"] = proof["evidence_id"]
            self.evidence.append(proof["evidence_id"])
        if name == "knowledge_save_code_answer" and value.get("saved"):
            self.saved_analysis_id = value["analysis_id"]
            self.grant = None
            self.reader = None
            self.glob_example = ""
            self.symbol_enabled = False
            self.evidence.clear()
            self.progress = CodeInvestigation()
            self.resume_pending = False
        return result

    async def _install_access(self, access: dict[str, Any]) -> None:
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
        if self.closing or self.answers.unavailable:
            raise CodeKnowledgeError("CODE_SOURCE_READS_CLOSED")
        if self.reader is None or grant != self.grant:
            if self.pending:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
            reader = CodeCheckoutReader(self.volume_root, grant)
            example = await _tracked_io(self._glob_example, reader)
            if self.closing or self.answers.unavailable or self.pending:
                raise CodeKnowledgeError("CODE_SOURCE_GRANT_CHANGED")
            self.require_active()
            self.reader = reader
            self.miss_explained = False
            self.glob_example = example
            self.evidence.clear()
            self.progress = CodeInvestigation()
            self.symbol_enabled = False
            self.resume_pending = False
        else:
            self.reader.identity.check()
            # 等价授权无需更换对象，在途提示仍以原授权身份复核。
            grant = self.grant
        self.grant = grant
