"""用基线镜像中的固定 FP32 模型和本地候选实现交替评分，仅用合成数据。"""

import resource
from statistics import median
from time import monotonic

from services.knowledge_embedding.online_queue import InferenceDeadline
from services.knowledge_reranker import engine as baseline
import candidate


def compare():
    model = baseline.RerankerEngine()
    query = "核对订单审批条件"
    for sample, sizes in (
        ("duplicate", [8] * 16),
        ("position", [8] * 6),
        ("mixed", [18] + [10] * 8),
        ("equal", [10] * 5),
        ("unique", [8, 7, 5, 4, 3]),
        ("tail", [22, 21, 20, 8, 5, 4, 3, 2, 1]),
    ):
        docs = [
            [
                ("订单审批通过后允许提交。" * n)
                + str(0 if sample in ("duplicate", "position") else i)
            ]
            for i, n in enumerate(sizes)
        ]
        times = [[], []]
        difference = 0.0
        reference = None
        costs = []
        for module in (baseline, candidate):
            pairs = module.prepare_pairs(model.tokenizer, query, docs, InferenceDeadline([])).inputs
            split = module.microbatches
            if module is candidate and len(set(map(tuple, pairs))) < len(pairs):
                split = candidate._initial_batches
            batches = list(split(sorted(pairs, key=len, reverse=True)))
            if module is candidate:
                batches = list({tuple(map(tuple, b)): b for b in batches}.values())
                pairs = [row for batch in batches for row in batch]
            padded = sum(len(b) * max(map(len, b)) for b in batches)
            costs.append([len(pairs), len(batches), padded, padded - sum(map(len, pairs))])
        assert costs[1][1] <= costs[0][1] and costs[1][2] <= costs[0][2]
        for run in range(3):
            for i in (run % 2, 1 - run % 2):
                start = monotonic()
                result = (baseline, candidate)[i].RerankerEngine.rank(
                    model, query, docs, InferenceDeadline([])
                )
                times[i].append(round((monotonic() - start) * 1000))
                reference = reference or result
                assert all(result[k] == reference[k] for k in ("token_counts", "truncated"))
                a, b = reference["scores"], result["scores"]
                if sorted(range(len(a)), key=a.__getitem__) != sorted(
                    range(len(b)), key=b.__getitem__
                ):
                    raise AssertionError(("ranking drift", sample))
                difference = max(difference, max(abs(x - y) for x, y in zip(a, b, strict=True)))
                assert difference < 0.0001
        print(
            sample,
            costs,
            list(map(median, times)),
            difference,
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            flush=True,
        )


if __name__ == "__main__":
    compare()
