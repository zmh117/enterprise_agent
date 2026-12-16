"""隔离运行固定 CPU 模型。仅使用合成输入，按相同候选集对比拆批前后的结果。"""

from statistics import median
from time import monotonic

from services.knowledge_embedding.online_queue import InferenceDeadline
from services.knowledge_reranker import engine


def original_batches(inputs):
    # 每组仅四项，合计补齐后低于原批次上限。
    assert len(inputs) <= 8 and max(map(len, inputs)) * len(inputs) <= 8192
    yield inputs


def compare():
    model = engine.RerankerEngine()
    current = engine.microbatches
    phrases = [
        "订单在审批通过并且库存足够时允许发布。",
        "发货需要确认收货地点和承运人信息。",
        "退货处理需要核对原始单据。",
        "审批失败时不允许发布订单。",
    ]
    for sample, sizes in (
        ("short", [9, 9, 9, 9]),
        ("mixed", [41, 16, 9, 4]),
        ("long", [42, 43, 42, 42]),
    ):
        docs = [[(p * n)[:1780]] for p, n in zip(phrases, sizes, strict=True)]
        original, optimized = [], []
        reference = None
        difference = 0.0
        for run in range(3):
            modes = [(original_batches, original), (current, optimized)]
            for batches, times in modes if run % 2 == 0 else reversed(modes):
                engine.microbatches = batches
                start = monotonic()
                try:
                    result = model.rank("请核对发布订单的审批条件。", docs, InferenceDeadline([]))
                finally:
                    engine.microbatches = current
                times.append(round((monotonic() - start) * 1000))
                reference = reference or result
                for key in ("token_counts", "truncated"):
                    assert reference[key] == result[key]
                expected, actual = reference["scores"], result["scores"]
                assert sorted(range(4), key=expected.__getitem__) == sorted(
                    range(4), key=actual.__getitem__
                )
                difference = max(
                    difference, max(abs(a - b) for a, b in zip(expected, actual, strict=True))
                )
                assert difference < 0.0001
        print(
            sample,
            "baseline_ms",
            median(original),
            "optimized_ms",
            median(optimized),
            "max_score_delta",
            difference,
            flush=True,
        )


if __name__ == "__main__":
    compare()
