"""同一读取授权内的定位和证据提示。只影响下一步建议，不裁剪结果或限制后续工具。"""

from typing import Any

from app.modules.knowledge.domain.normalization import digest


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
        self._queries: set[str] = set()
        self._broad_scopes: set[str] = set()
        self._search_count = 0
        self._since_read = 0

    @property
    def progress_counts(self) -> tuple[int, int, int]:
        """只返回调查计数，不向审计暴露路径和查询。"""
        return self._read_count, len(self._reads), self._search_count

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
        previous = next((ref for a, b, ref in reversed(ranges) if a <= start and b >= end), None)
        if metrics is not None:
            overlap: set[int] = set()
            for a, b, _ in ranges:
                overlap.update(range(max(a, start), min(b, end) + 1))
            metrics.update(read_lines=end - start + 1, overlap_lines=len(overlap))
        self._read_count += 1
        self._since_read = 0
        hint = ""
        if previous:
            hint = f"。该范围也在 {previous} 内。仅在有新疑点时扩读上下文，避免重复取证。"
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
                proof = next((r for a, b, r in reversed(ranges) if a <= line <= b), None)
                if proof:
                    existing.setdefault(proof, f"#{n} L{line} 已有 {proof}")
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
        if len(batch) > 1:
            hint += "相关范围同轮并行 Read，必要时扩读。"
        if limited or len(ready) > len(batch) or len(existing) > 4:
            hint += "仅列部分定位，按需补查。"
        return hint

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
