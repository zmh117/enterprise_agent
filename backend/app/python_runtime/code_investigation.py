"""同一读取授权内的定位和证据提示。只影响下一步建议，不裁剪结果或限制后续工具。"""

import re
from pathlib import Path
from typing import Any

from app.modules.knowledge.domain.normalization import digest


def _gaps(start: int, end: int, ranges: list[tuple[int, int, str]]) -> list[tuple[int, int]]:
    """仅为计算缺口合并闭区间，逐条证据边界不变。"""
    gaps = []
    cursor = start
    for left, right, _ in sorted(ranges):
        if left > end:
            break
        if left > cursor:
            gaps.append((cursor, left - 1))
        cursor = max(cursor, right + 1)
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def _windows(
    lines: list[int], covered: list[tuple[int, int, str]]
) -> list[tuple[int, int, list[int]]]:
    """合并临近位置。建议窗口不穿过已取证区间，模型仍可扩读。"""
    windows: list[tuple[int, int, list[int]]] = []
    for line in lines:
        left, right = max(1, line - 20), line + 43
        for start, end, _ in covered:
            if end < line:
                left = max(left, end + 1)
            elif start > line:
                right = min(right, start - 1)
        if windows:
            start, end, hits = windows[-1]
            if line <= end or (left <= end + 1 and right - start < 160):
                windows[-1] = (start, min(start + 159, max(end, right)), [*hits, line])
                continue
            left = max(left, end + 1)
        windows.append((left, right, [line]))
    return windows


def _batch(ready: list[tuple[int, int, str, set[int]]]) -> list[str]:
    """先覆盖不同关键词，再按文件轮流选取窗口，最多四个并行读取。"""
    candidates = sorted(ready, key=lambda item: item[:2])
    seen: set[int] = set()
    batch: list[str] = []
    while candidates and len(batch) < 4:
        selected = max(candidates, key=lambda item: len(item[3] - seen))
        candidates.remove(selected)
        seen.update(selected[3])
        batch.append(selected[2])
    return batch


class CodeInvestigation:
    def __init__(self) -> None:
        # 仅在当前授权和调查分支内保留元数据，条数受 Job 工具预算约束。
        self._reads: dict[str, list[tuple[int, int, str]]] = {}
        self._read_count = 0
        self.last_glob_error = ""
        self.last_glob_turn = 0
        self._mcp_hints: dict[str, str] = {}
        self._queries: set[str] = set()
        self._broad_scopes: set[str] = set()
        self._fallback_scopes: set[str] = set()
        self._last_route_turn = 0
        self._symbol_names: set[str] = set()
        self._checked_names: set[str] = set()
        self._definitions: set[str] = set()
        self._symbol_suggestions = 0
        self.symbol_unavailable = False
        self._search_count = 0
        self._since_read = 0

    @property
    def progress_counts(self) -> tuple[int, int, int]:
        """只返回调查计数，不向审计暴露路径和查询。"""
        return self._read_count, len(self._reads), self._search_count

    def coverage(self, path: str, start: int, end: int | None) -> str:
        """只提示与本次定位相交的真实证据。符号可能只有起点。"""
        last = start if end is None else end
        ranges = [
            entry
            for entry in self._reads.get(digest(path), [])
            if entry[0] <= last and entry[1] >= start
        ]
        if not ranges:
            return ""
        parts = []
        for a, b, ref in reversed(ranges[-4:]):
            entry = f"{ref} L{a}-{b}"
            if len(entry) > 128:
                break
            parts.append(entry)
        summary = "已读 " + "、".join(parts)
        if len(parts) < len(ranges):
            summary += "（部分引用省略）"
        if end is None:
            return summary + "，只定位起始行，须核验实现范围"
        gaps = _gaps(start, end, ranges)
        if gaps:
            summary += "，未读 " + "、".join(f"L{a}-{b}" for a, b in gaps[:4])
            if len(gaps) > 4:
                summary += "（其余缺口省略）"
        return summary

    def symbol_hint(self, root: Path, matches: list[dict[str, Any]]) -> str:
        # 只关联宿主刚验证过的定位结果。PostToolUse 的正文不作为可信数据。
        if not self._reads:
            return ""
        parts: list[str] = []
        for n, match in enumerate(matches, 1):
            path = str(root / match["path"].removeprefix("source/"))
            hint = self.coverage(path, match["line"], match["end"])
            if hint:
                entry = f"候选 #{n} {hint}"
                if len(parts) >= 4 or sum(map(len, parts)) + len(entry) > 1200:
                    parts.append("其余提示省略")
                    break
                parts.append(entry)
        return "。".join(parts) + "。已读不等于结论成立，按需扩读复核。" if parts else ""

    def remember_mcp_hint(self, name: str, args: dict[str, Any], hint: str) -> None:
        # SDK 可能只传递结构化结果。仅将主执行的已验证指引关联到对应后置钩子。
        key = digest([name, args])
        self._mcp_hints.pop(key, None)
        if hint:
            if len(self._mcp_hints) >= 4:
                self._mcp_hints.pop(next(iter(self._mcp_hints)))
            self._mcp_hints[key] = hint

    def take_mcp_hint(self, name: str, args: dict[str, Any]) -> str:
        return self._mcp_hints.pop(digest([name, args]), "")

    def read(
        self,
        path: str,
        start: int,
        end: int,
        reference: str,
        *,
        metrics: dict[str, int] | None = None,
    ) -> str:
        ranges = self._reads.setdefault(digest(path), [])
        size = end - start + 1
        overlap = size - sum(b - a + 1 for a, b in _gaps(start, end, ranges))
        if metrics is not None:
            metrics.update(read_lines=size, overlap_lines=overlap)
        self._read_count += 1
        self._since_read = 0
        hint = ""
        if overlap == size:
            hint = f"。此前{self.coverage(path, start, end)}。同一事实证据充分时沿用原引用，必要时重读复核。"
        elif self._read_count in (3, 6, 12, 18, 24, 36):
            recent = "，".join(f"L{a}-{b} {ref}" for a, b, ref in reversed(ranges[-3:]))
            hint = (
                (f"。同文件已核验 {recent}" if recent else "")
                + "。核对用户问题的每项结论、前提和例外。仅补查会改变回答的缺口或冲突，"
                "独立读取可同轮发起。证据已充分则保存并回答，未证实内容保持未知。"
            )
        ranges.append((start, end, reference))
        return hint

    def _plan(
        self,
        locations: list[tuple[str, int]],
        terms: dict[str, dict[int, int]],
        limited: bool,
        metrics: dict[str, int] | None,
    ) -> str:
        by_file: dict[str, list[int]] = {}
        for path, line in locations:
            by_file.setdefault(path, []).append(line)
        ready: list[tuple[int, int, str, set[int]]] = []
        existing: dict[str, str] = {}
        covered = 0
        for n, (path, lines) in enumerate(by_file.items(), 1):
            ranges = self._reads.get(digest(path), [])
            pending = []
            for line in sorted(set(lines)):
                proof = next((r for r in reversed(ranges) if r[0] <= line <= r[1]), None)
                if proof:
                    a, b, ref = proof
                    existing.setdefault(ref, f"#{n} L{line} 已有 {ref} L{a}-{b}")
                    covered += 1
                else:
                    pending.append(line)
            for rank, (start, end, hits) in enumerate(_windows(pending, ranges)):
                indices = {i for i, at in terms.get(path, {}).items() if at in hits}
                detail = f"#{n} L{','.join(map(str, hits))} offset={start} limit={end - start + 1}"
                if indices:
                    detail += f" 词{','.join(map(str, sorted(indices)))}"
                ready.append((rank, n, detail, indices))
        batch = _batch(ready)
        if metrics is not None:
            metrics.update(
                located_lines=len(locations), covered_locations=covered, suggested_reads=len(batch)
            )
        if not locations:
            return ""
        details = [*batch, *list(existing.values())[:4]]
        hint = "文件按首次出现编号。" + "，".join(details) + "。"
        if existing:
            hint += "已读仅指所列行段。原文足以证明同一事实时沿用引用，缺上下文或需复核时重读。"
        if len(batch) > 1:
            hint += "相关范围同轮并行 Read，必要时扩读。"
        if limited or len(ready) > len(batch) or len(existing) > 4:
            hint += "仅列部分定位，按需补查。"
        return hint

    def symbol_checked(self, name: str, *, unavailable: bool) -> None:
        self._checked_names.add(digest(name))
        self.symbol_unavailable |= unavailable

    def visible_call(self, text: str, turn: int, metrics: dict[str, int]) -> str:
        """只采用完整的简单调用语句，不把代码或参数作为提示发送。"""
        names = set()
        for line in text.splitlines():
            if any(c in line for c in ("//", "/*", "*/", chr(39), chr(34), chr(96), "#")):
                continue
            match = re.fullmatch(
                r"\s*(?:return\s+|(?:\w+\s+)?\w+\s*=\s*)?(?:(?:\w+)(?:->|::|\.))*([A-Za-z_]\w{2,127})\s*\([^(){};]*\)\s*;?\s*",
                line,
            )
            if match and match[1] not in {
                "for",
                "while",
                "switch",
                "catch",
                "return",
                "sizeof",
                "throw",
                "assert",
                "elif",
                "with",
                "typeof",
                "delete",
                "new",
                "static_assert",
                "foreach",
                "synchronized",
                "using",
                "lock",
                "when",
                "case",
                "else",
                "try",
            }:
                names.add(match[1])
            elif definition := re.match(
                r"^\s*(?:[\w:*&<>]+\s+)+(?:\w+::)*([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{",
                line,
            ):
                self._definitions.add(digest(definition[1]))
            elif re.search(r"\b[A-Za-z_]\w*\s*\(", line):
                return ""
        if len(names) != 1:
            return ""
        return self.route_hint({}, metrics, 0, turn, symbol=names.pop())

    def route_hint(
        self,
        options: dict[str, Any],
        metrics: dict[str, int],
        scanned: int,
        turn: int,
        *,
        symbol: str = "",
    ) -> str:
        """只对本次真实扫描反馈建议，不能用索引排除量估算搜索成本。"""
        if turn and turn <= self._last_route_turn:
            return ""
        located = metrics.get("located_lines", 0)
        covered = located > 0 and located == metrics.get("covered_locations")
        if (
            symbol
            and not self.symbol_unavailable
            and not covered
            and self._symbol_suggestions < 3
            and digest(symbol) not in self._symbol_names
            and digest(symbol) not in self._checked_names
            and digest(symbol) not in self._definitions
        ):
            self._symbol_names.add(digest(symbol))
            self._symbol_suggestions += 1
            self._last_route_turn = max(turn, self._last_route_turn)
            metrics["symbol_hint"] = 1
            return (
                "若仍需找定义，优先用 lookup_source_symbol 查询刚才的精确名称，按 scope 或 path 消歧。"
                "查引用继续用 Grep，已知行段直接 Read。定位不能作证。"
            )
        if scanned < 512 or metrics.get("index_used"):
            return ""
        fallback = metrics.get("index_fallback", 0)
        reason = metrics.get("pattern_fallback", 0) if fallback == 1 else 0
        key = digest([options.get(k) for k in ("path", "glob", "type_globs")] + [fallback, reason])
        if key in self._fallback_scopes:
            return ""
        self._fallback_scopes.add(key)
        self._last_route_turn = max(turn, self._last_route_turn)
        metrics["broad_hint"] = 1
        return (
            "本次大范围扫描未用索引。若不影响覆盖，可用至少三个字符的精确文字、已知类型或授权子目录定位。"
            "仍需核对其他入口或例外时继续跨目录查证。"
        )

    def search(
        self,
        options: dict[str, Any],
        scanned: int,
        locations: list[tuple[str, int]],
        incomplete: bool,
        *,
        terms: dict[str, dict[int, int]] | None = None,
        limited: bool = False,
        metrics: dict[str, int] | None = None,
    ) -> str:
        key = digest(options)
        repeated = key in self._queries
        self._queries.add(key)
        self._search_count += 1
        self._since_read += 1
        broad_repeat = False
        if scanned >= 512:
            scope = digest([options.get(k) for k in ("path", "glob", "type_globs")])
            broad_repeat = scope in self._broad_scopes
            self._broad_scopes.add(scope)

        hints = [self._plan(locations, terms or {}, limited, metrics)]
        if repeated:
            hints.append("本次已执行过相同检索。复用已有定位，改查尚未核实的条件或反例。")
        elif broad_repeat or self._since_read == 3:
            hints.append(
                "已有多次检索。优先读关键命中，剩余符号按目录合并为 A|B，必要时继续跨模块核查。"
            )
        if incomplete and (broad_repeat or repeated):
            hints.append("当前覆盖不完整，缩小范围分别验证各符号，不能据此断言不存在。")
        return "".join(hints)
