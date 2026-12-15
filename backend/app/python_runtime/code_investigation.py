"""同一读取授权内的定位和证据提示。只影响下一步建议，不裁剪结果或限制后续工具。"""

from collections import deque
from typing import Any

from app.modules.knowledge.domain.normalization import digest


class CodeInvestigation:
    def __init__(self) -> None:
        self._reads: deque[tuple[str, int, int, str]] = deque(maxlen=48)
        self._queries: deque[str] = deque(maxlen=32)
        self._broad_scopes: deque[str] = deque(maxlen=12)
        self._since_read = 0

    def _covering(self, path: str, start: int, end: int) -> str | None:
        key = digest(path)
        for name, left, right, reference in reversed(self._reads):
            if name == key and left <= start and right >= end:
                return reference
        return None

    def read(self, path: str, start: int, end: int, reference: str) -> str:
        previous = self._covering(path, start, end)
        self._reads.append((digest(path), start, end, reference))
        self._since_read = 0
        if previous:
            return f"。该范围也在 {previous} 内。仅在有新疑点时扩读上下文，避免重复取证。"
        if len(self._reads) in (3, 6, 12, 18, 24, 36):
            return (
                "。核对用户问题的每项结论、前提和例外。仅补查会改变回答的缺口或冲突，"
                "独立读取可同轮发起。证据已充分则保存并回答，未证实内容保持未知。"
            )
        return ""

    def search(
        self,
        options: dict[str, Any],
        scanned: int,
        locations: list[tuple[str, int]],
        incomplete: bool,
    ) -> str:
        key = digest(options)
        repeated = key in self._queries
        self._queries.append(key)
        self._since_read += 1
        broad_repeat = False
        if scanned >= 512:
            scope = digest([options.get(k) for k in ("path", "glob", "type_globs")])
            broad_repeat = scope in self._broad_scopes
            self._broad_scopes.append(scope)

        hints = []
        if locations:
            targets = []
            for n, (path, line) in enumerate(locations[:6], 1):
                ref = self._covering(path, line, line)
                detail = f"已有 {ref}" if ref else f"offset={max(1, line - 20)}"
                targets.append(f"#{n} L{line} {detail}")
            hints.append(
                "按本次返回的文件首次出现顺序定位，行号仅供导航。" + "，".join(targets) + "。"
            )
            if len(locations) > 1:
                hints.append("选出与问题相关且独立的范围，同轮并行 Read，必要时扩读完整分支。")
        if repeated:
            hints.append("本次已执行过相同检索。复用已有定位，改查尚未核实的条件或反例。")
        elif broad_repeat or self._since_read == 3:
            hints.append(
                "已有多次检索。优先读关键命中，剩余符号按目录合并为 A|B，必要时继续跨模块核查。"
            )
        if incomplete and (broad_repeat or repeated):
            hints.append("当前覆盖不完整，缩小范围分别验证各符号，不能据此断言不存在。")
        return "".join(hints)
