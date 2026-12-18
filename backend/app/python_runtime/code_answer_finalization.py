"""本次任务的问题绑定、源码拒绝恢复及保存提醒。"""

import re
import time
from typing import Any

from app.modules.agent.domain.runtime import ToolCallBudget
from app.python_runtime.turn_budget import TurnBudget
from app.modules.knowledge.domain.code_answers import (
    normalized_question,
    outcome_claims,
    required_outcomes,
)
from app.modules.knowledge.domain.code_contracts import CodeKnowledgeError

_Scope = tuple[str, str, str, str, int]
_NOTICE = "本次未能核验指定版本的源码，相关结论仍需确认。"


def _scope(search: dict[str, Any]) -> _Scope:
    return (
        search["environment"],
        search["knowledge_base_id"],
        search["source_id"],
        search["checkout_id"],
        search["requested_revision"],
    )


_TERMINAL_ERRORS = frozenset(
    {
        "knowledge_job_denied",
        "knowledge_authorization_changed",
        "knowledge_principal_refresh_failed",
        "knowledge_mcp_authentication_failed",
        "knowledge_mcp_context_invalid",
        "knowledge_resource_unavailable",
        "knowledge_resource_changed",
        "knowledge_source_unavailable",
        "knowledge_source_changed",
        "knowledge_search_budget_exhausted",
        "CODE_AUTHORIZATION_CHANGED",
        "CODE_EXECUTION_ENDED",
        "CODE_READ_GRANT_EXPIRED",
        "CODE_SOURCE_GRANT_CHANGED",
        "CODE_SOURCE_GRANT_DENIED",
        "CODE_SOURCE_CAPABILITY_CHANGED",
        "CODE_CONFIGURATION_CHANGED",
        "CODE_SAVE_GRANT_INVALID",
        "runtime_timeout",
        "runtime_cancelled",
    }
)


class CriticalReview:
    """阻止第一次带关键缺口的保存关闭读取，保留原会话的一次补查机会。"""

    def __init__(self, turns: TurnBudget, tools: ToolCallBudget, deadline: float) -> None:
        self.turns, self.tools, self.deadline = turns, tools, deadline
        self.analysis: str | None = None
        self.proofs: set[str] = set()
        self.missing_outcomes: set[str] = set()
        self.declared_outcomes: set[str] = set()
        self.metrics: dict[str, Any] = {"status": "not_needed", "prompted": False, "reads": 0}

    def observe(self, analysis: str, proof: str) -> None:
        if self.analysis == analysis:
            self.proofs.add(proof)
            self.metrics["reads"] = len(self.proofs)

    def check(self, arguments: dict[str, Any], *, can_review: bool) -> None:
        analysis = arguments["analysis_id"]
        result = arguments["result"]
        outcomes = outcome_claims(result)
        missing = {name for name, ref in outcomes.items() if ref is None}
        critical = sum(
            not isinstance(item, dict) or item.get("critical", True) is not False
            for item in result.get("unknowns", [])
        )
        # 同一个缺口也可能列在 unknowns 中。即使漏标，也不能忽略尚未核实的结果。
        critical = max(critical, len(missing))
        if self.analysis == analysis:
            self.declared_outcomes.update(outcomes)
            self.missing_outcomes.update(missing)
            if result["support_status"] == "supported":
                reviewed = {
                    claim["claim_id"]
                    for claim in result["claims"]
                    if self.proofs.intersection(claim["evidence_ids"])
                }
                if (
                    critical
                    or not reviewed
                    or not self.declared_outcomes.issubset(outcomes)
                    or any(outcomes.get(name) not in reviewed for name in self.missing_outcomes)
                ):
                    self.metrics["status"] = "missing_evidence"
                    raise CodeKnowledgeError("CODE_REVIEW_EVIDENCE_REQUIRED")
                self.metrics["status"] = "new_evidence_cited"
            else:
                self.metrics["status"] = "unresolved"
            return
        if not critical or self.analysis is not None:
            return
        self.metrics["critical"] = critical
        # 即使预算不足以发起补查，也不能在纠正保存参数时删除已声明的缺口。
        self.analysis = analysis
        self.missing_outcomes = missing
        self.declared_outcomes = set(outcomes)
        if (
            not can_review
            or self.turns.failure
            or self.turns.charged + 4 > self.turns.maximum
            or self.tools.maximum - self.tools.attempted < 4
            or self.deadline - time.monotonic() < 30
        ):
            self.metrics["status"] = "no_review_budget" if can_review else "unavailable"
            if result["support_status"] == "supported":
                raise CodeKnowledgeError("CODE_CRITICAL_DEPENDENCY_UNKNOWN")
            return
        self.metrics.update(status="requested", prompted=True)
        raise CodeKnowledgeError("CODE_CRITICAL_REVIEW_REQUIRED")


class CodeAnswerFinalization:
    def __init__(self) -> None:
        self.searches: dict[str, dict[str, Any]] = {}
        self.analyses: dict[str, dict[str, Any]] = {}
        self.search_metrics: dict[str, dict[str, int]] = {}
        self._comparisons: dict[tuple[Any, ...], tuple[set[str], set[str]]] = {}
        self._read_sources: dict[str, str] = {}
        self.search_hint = ""
        self.reminded = False
        self.unavailable = False
        self.answer_before_reminder = ""
        self._last_scope: _Scope | None = None
        self._denied: set[_Scope] = set()
        self._full_answers: dict[str, _Scope] = {}
        self._recovery_sent = False
        self._update_requested = False
        self._coverage_reminded: set[str] = set()
        self.coverage_metrics = dict(required=0, missing=0, corrections=0, corrected=0, rejected=0)

    def missing_grant(self) -> None:
        if self._last_scope is not None:
            self._denied.add(self._last_scope)

    def verified_read(self, analysis_id: str) -> None:
        if self._denied and analysis_id in self.analyses:
            self._denied.discard(_scope(self.analyses[analysis_id]))

    def _observe_answer(self, value: dict[str, Any]) -> None:
        search = self.searches.get(value.get("search_id", ""))
        if (
            search is not None
            and value.get("content_scope") == "full_answer"
            and value.get("support_status") == "supported"
            and value.get("match_kind") == "exact"
            and value.get("requires_verification") is False
            and all(
                value.get(k) == search[k] for k in ("knowledge_base_id", "environment", "source_id")
            )
            and all(
                value.get(k) == search["requested_revision"]
                for k in ("requested_revision", "matched_revision", "svn_revision")
            )
            and value.get("document_id")
            and value.get("revision_id")
        ):
            ref = f"{value['document_id']}@{value['revision_id']}"
            self._full_answers[ref] = _scope(search)
            identifier = value["search_id"]
            if identifier in self.search_metrics:
                self.search_metrics[identifier]["full_reads"] += 1
                self._read_sources[ref] = identifier

    def qualify(self, answer: str) -> str:
        refs = re.findall(
            r"<!--\s*code-answer:([A-Za-z0-9_-]{1,200}@[A-Za-z0-9_-]{1,200})\s*-->", answer
        )
        for identifier, metrics in self.search_metrics.items():
            metrics["cited"] = sum(self._read_sources.get(ref) == identifier for ref in set(refs))
        if not self._denied or answer.startswith(_NOTICE):
            return answer
        if self._denied.issubset({self._full_answers[r] for r in refs if r in self._full_answers}):
            return answer
        return _NOTICE + "\n\n" + answer

    def check_coverage(self, arguments: dict[str, Any]) -> None:
        """在读取排空前区分结构缺项和明确声明的关键未知。"""
        analysis = arguments["analysis_id"]
        result = arguments["result"]
        targets = required_outcomes(self.analyses[analysis].get("required_outcomes"))
        metrics = self.coverage_metrics
        try:
            outcomes = outcome_claims(result)
        except CodeKnowledgeError:
            metrics["rejected"] += 1
            raise
        missing = set(targets).difference(outcomes)
        if missing and result["support_status"] == "supported":
            metrics["missing"] += len(missing)
            metrics["rejected"] += 1
            if analysis in self._coverage_reminded:
                raise CodeKnowledgeError("CODE_OUTCOME_COVERAGE_UNRESOLVED")
            self._coverage_reminded.add(analysis)
            metrics["corrections"] += 1
            error = CodeKnowledgeError("CODE_OUTCOME_COVERAGE_MISSING")
            error.diagnostic = {"missing_count": len(missing)}
            raise error
        if not missing and analysis in self._coverage_reminded:
            metrics["corrected"] = 1

    def prepare(self, name: str, arguments: dict[str, Any]) -> None:
        if name == "knowledge_svn_update":
            search = self.searches.get(arguments["search_id"])
            if search is None or self.search_metrics.get(arguments["search_id"], {}).get("higher"):
                raise CodeKnowledgeError("CODE_SUCCESSFUL_SEARCH_REQUIRED")
            if (
                any(
                    arguments[key] != search[key]
                    for key in ("environment", "knowledge_base_id", "source_id", "checkout_id")
                )
                or arguments["revision"] != search["requested_revision"]
            ):
                raise CodeKnowledgeError("CODE_SEARCH_CONTEXT_CHANGED")
            # A submitted update may still be in flight. Never ask to resubmit it on Stop.
            required_outcomes(arguments.get("required_outcomes"))
            self._update_requested = True
        elif name == "knowledge_save_code_answer":
            search = self.analyses.get(arguments["analysis_id"])
            if search is None:
                raise CodeKnowledgeError("CODE_SUCCESSFUL_SEARCH_REQUIRED")
            if any(arguments[key] != search[key] for key in ("environment", "knowledge_base_id")):
                raise CodeKnowledgeError("CODE_ANALYSIS_MISMATCH")
            # Keep the public schema and server hash validation. The host owns this
            # field; a paraphrase supplied by the model cannot change answer identity.
            arguments["question"] = search["question"]

    def _track_search(
        self, search: dict[str, Any], arguments: dict[str, Any], value: dict[str, Any]
    ) -> None:
        higher = (
            value.get("match_kind") == "higher_revision_hint"
            or arguments.get("version_mode") == "next_higher_hint"
        )
        key = (
            *_scope(search),
            value.get("resource_revision_id"),
            value.get("index_id"),
            higher,
            arguments.get("top_k", 10),
        )
        questions, seen = self._comparisons.setdefault(key, (set(), set()))
        question = search["question"]
        refs = {
            d["document_id"] + "@" + d["revision_id"]
            for d in value.get("documents", [])
            if d.get("document_id") and d.get("revision_id")
        }
        repeated = question in questions
        self.search_metrics[value["search_id"]] = dict(
            first=int(not questions),
            repeat=int(repeated),
            changed_query=int(bool(questions) and not repeated),
            higher=int(higher),
            returned=len(refs),
            new_candidates=len(refs - seen),
            partial=int(bool(value.get("partial"))),
            full_reads=0,
            cited=0,
        )
        seen.update(refs)
        questions.add(question)
        if higher:
            self.search_hint = "较高版本只作线索，不能作为指定版本的结论或授权依据。"
            return
        self.search_hint = (
            "同范围已查过相同问题。若条件和证据无变化，不要原样重搜。" if repeated else ""
        )
        if refs:
            self.search_hint += "先用本次 search_id 和候选标识调用 knowledge_get_code_answer，核对完整答案、条件和例外。证据充分即复用。"
        self.search_hint += "仅源码能证明的缺口沿本次 exact 检索申请核验。只有遗漏术语或条件且能带来新证据时，才保留原问题、否定和条件做一次同义补搜。"

    def observe(self, name: str, arguments: dict[str, Any], value: dict[str, Any]) -> None:
        if name == "knowledge_search" and value.get("source_kind") == "code":
            search = {
                key: value[key]
                for key in (
                    "environment",
                    "knowledge_base_id",
                    "source_id",
                    "checkout_id",
                    "requested_revision",
                )
            }
            search["question"] = normalized_question(arguments["query"])
            identifier = value["search_id"]
            previous = self.searches.setdefault(identifier, search)
            if previous != search:
                raise CodeKnowledgeError("CODE_SEARCH_CONTEXT_CHANGED")
            self._track_search(search, arguments, value)
            self._last_scope = _scope(search)
        elif name == "knowledge_get_code_answer":
            self._observe_answer(value)
        elif name == "knowledge_svn_update" and value.get("state") in {
            "queued",
            "running",
            "succeeded",
        }:
            self.prepare(name, arguments)
            search = self.searches[arguments["search_id"]]
            if value["svn_revision"] != search["requested_revision"]:
                raise CodeKnowledgeError("CODE_SEARCH_CONTEXT_CHANGED")
            bound = {
                **search,
                "required_outcomes": required_outcomes(arguments["required_outcomes"]),
            }
            if value["analysis_id"] not in self.analyses:
                self.coverage_metrics["required"] += len(bound["required_outcomes"])
            previous = self.analyses.setdefault(value["analysis_id"], bound)
            if previous != bound:
                raise CodeKnowledgeError("CODE_ANALYSIS_MISMATCH")

    def failed(self, code: str) -> None:
        if code in _TERMINAL_ERRORS:
            self.unavailable = True

    def stop(
        self, analysis_id: str | None, *, budget_available: bool, answer: str
    ) -> dict[str, Any]:
        if self.reminded or self.unavailable or not budget_available or not answer.strip():
            return {}
        if analysis_id is None:
            if self._recovery_sent or self._update_requested or self.analyses or not self._denied:
                return {}
            qualified = self.qualify(answer)
            if qualified == answer:
                return {}
            self._recovery_sent = True
            self.answer_before_reminder = qualified
            return {
                "decision": "block",
                "reason": (
                    "源码定位在取得授权前被拒，历史消息和搜索片段不足以核验。"
                    "若已有匹配候选，用 knowledge_get_code_answer 读取同版本完整答案，"
                    "核对适用条件和例外，采纳时附内部引用。仍缺证据时用本次有效检索的 "
                    "search_id 调用 knowledge_svn_update，逐项填写 required_outcomes（纯事实传 []），按 operation_id 查询 "
                    "knowledge_get_source_operation 直到收到 source_access.directory，"
                    "再读取相关源码并保存。权限拒绝或预算不足时停止补查并明确哪些结论未核验。"
                ),
            }
        if analysis_id not in self.analyses:
            return {}
        self.reminded = True
        self.answer_before_reminder = answer
        return {
            "decision": "block",
            "reason": (
                "本次源码分析尚无成功的结果保存回执。请在原任务剩余预算内调用一次 "
                "knowledge_save_code_answer，然后给出业务回答。question 由宿主绑定成功检索；"
                "对照 required_outcomes 原名及新增关键结果保留执行过程，按路径填写 coverage.outcome_claims，未证实的结果填 null，不把受理写成完成。"
                "只使用本次实际取得的证据，关键证据不足或矛盾时保存 partial/conflicted，"
                "不能为入库改成 supported。若之前的保存因传输故障结果不明，保持原 "
                "request_key 和完整内容；参数错误仅按实际证据纠正。"
                "本次只补救一次，失败仍可给出业务回答，不声称知识已保存。"
            ),
        }
